"""Per-harness handlers for settings, compaction, and cost-popup events on native sessions.

The runner's ``/events`` route dispatches ``model_change``, ``effort_change``,
``compact`` and similar control events here for native (TUI-backed) harnesses.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import threading
import time
import urllib.parse
import weakref
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.effort_default import SavedDefaultGuard
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.harnesses.codex_native.app_server import CodexNativeAppServer
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState

import httpx
from fastapi.responses import JSONResponse, Response

from omnigent.debug_logging import debug_event
from omnigent.errors import OmnigentError
from omnigent.harness_aliases import native_terminal_name
from omnigent.harnesses.codex_native.timeouts import (
    APP_SERVER_READY_TIMEOUT_SECONDS as _CODEX_SETTINGS_LAUNCH_TIMEOUT_S,
)
from omnigent.harnesses.codex_native.timeouts import (
    SETTINGS_BRIDGE_READY_TIMEOUT_SECONDS as _CODEX_SETTINGS_READY_TIMEOUT_S,
)
from omnigent.inner.databricks_executor import DatabricksAuthError
from omnigent.runner.app_support import (
    _client_safe_error_detail,
    _SpecEntry,
)
from omnigent.runner.native import (
    _AUTO_OPENCODE_SERVERS,
    _SESSION_METADATA_PARAMS,
    _auto_create_opencode_terminal,
    _claude_native_bridge_id_for_session,
    _codex_native_model_from_spec,
    _CodexNativeModelOptionsNotReady,
    _opencode_model_options_from_catalog,
    _opencode_model_ref,
    _readvertise_live_claude_tmux_target,
)
from omnigent.runner.resource_registry import CODEX_NATIVE_TERMINAL_ROLE, SessionResourceRegistry
from omnigent.spec.types import AgentSpec
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    pass

_logger = logging.getLogger("omnigent.runner.app")


# After a stale-pane recreate the TUI reboots with ``--resume``. Poll until
# the input box is usable before typing into it. Only a recreate waits: a live
# pane is left to ``inject_slash_command``'s own composer reclaim. Same pacing
# as the other pane polls above (one tmux capture each). Module-level so tests
# can tighten the budget.
_CLAUDE_PANE_READY_TIMEOUT_S = 30.0


_CLAUDE_PANE_READY_POLL_S = 0.25


# Claude-native model switch confirmation: how long to watch the pane's
# statusLine snapshot for the switched model after typing ``/model``, and how
# often to re-read it. Module-level so tests can patch the pacing.
_CLAUDE_MODEL_CONFIRM_TIMEOUT_S = 10.0


_CLAUDE_MODEL_CONFIRM_POLL_S = 0.25


# A session woken for a control may still be booting its TUI, so typing waits for
# the prompt, capped so the rest fits the server's ~20s wait for the control.
_CLAUDE_CONTROL_PROMPT_WAIT_S = 9.0


# Whole-request budget for a control, under the server's ~20s forward timeout.
_CLAUDE_CONTROL_BUDGET_S = 18.0


class _ClaudeControlDeadline(threading.Event):
    """A ``cancellable_injection`` flag that sets itself once the control's budget is spent.

    The bridge checks the flag before every tmux key, pane capture and lock
    wait, so no key reaches the terminal after the server has rolled the
    control back.
    """

    def __init__(self, *, budget_s: float | None = None) -> None:
        super().__init__()
        self.at = time.monotonic() + (_CLAUDE_CONTROL_BUDGET_S if budget_s is None else budget_s)

    def remaining_s(self) -> float:
        return max(0.0, self.at - time.monotonic())

    def is_set(self) -> bool:
        return super().is_set() or time.monotonic() >= self.at

    def wait(self, timeout: float | None = None) -> bool:
        budget = self.remaining_s()
        return super().wait(budget if timeout is None else min(timeout, budget)) or self.is_set()


async def _drive_claude_pane(
    deadline: _ClaudeControlDeadline,
    function: Callable[..., Any],
    /,
    *args: Any,
    submit_started: threading.Event | None = None,
    **kwargs: Any,
) -> Any:
    """Run a pane-driving bridge call that stops sending keys at *deadline*."""
    from omnigent.harnesses.claude_native.bridge import cancellable_injection

    with cancellable_injection(deadline, submit_started=submit_started):
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except asyncio.CancelledError:
            deadline.set()
            raise


def _claude_waits_on_person(exc: BaseException) -> bool:
    """Whether the switch was refused only because the pane awaits the person's answer."""
    from omnigent.harnesses.claude_native.bridge import (
        ClaudeSignInPending,
        ClaudeTerminalDialog,
        ClaudeUserPromptPending,
    )

    return isinstance(exc, ClaudeSignInPending | ClaudeTerminalDialog | ClaudeUserPromptPending)


def _claude_pane_blocked_detail(exc: BaseException, *, retry: str) -> str | None:
    """
    Return a next step when the terminal is waiting on the person, else ``None``.

    :param exc: The exception the prompt wait or command injection raised.
    :param retry: What the person does once the pane is free, e.g. ``"switch models again"``.
    :returns: Client-facing detail ending with the pane tail the bridge
        captured, or ``None`` for failures with no person-actionable cause.
    """
    from omnigent.harnesses.claude_native.bridge import (
        ClaudePromptTimeout,
        ClaudeSignInPending,
        ClaudeTerminalDialog,
        ClaudeTerminalExited,
        ClaudeUserPromptPending,
        terminal_failure_tail,
    )

    if isinstance(exc, ClaudeSignInPending):
        # The bridge's remediation targets the chat card's live link, which this reply lacks.
        return f"{exc.title}. Finish the sign-in in the terminal, then {retry}."
    if isinstance(exc, ClaudeUserPromptPending):
        next_step = (
            f"Claude is waiting for an answer to a question or prompt. Answer it, then {retry}."
        )
    elif isinstance(exc, ClaudeTerminalDialog):
        next_step = (
            "Claude Code's terminal is showing a prompt or dialog. Open the terminal, "
            f"answer or dismiss it, then {retry}."
        )
    elif isinstance(exc, ClaudeTerminalExited):
        next_step = f"The Claude Code terminal has exited. Relaunch it, then {retry}."
    elif isinstance(exc, ClaudePromptTimeout):
        # Also raised for a slow boot or a startup crash, so hint rather than prescribe.
        next_step = (
            "Claude Code's input box never appeared. It may still be starting, or waiting "
            f"on a prompt such as a password. Check the terminal, then {retry}."
        )
    else:
        return None
    return next_step + terminal_failure_tail(str(exc))


# How long the detached watcher keeps answering a /model confirm dialog that
# pops after the active turn settles (a mid-turn switch queues in the
# composer), and how often it looks. Long turns are common; the watch is
# cheap (one tmux capture per poll) and never types blind.
_CLAUDE_MODEL_LATE_DIALOG_BUDGET_S = 1200.0


_CLAUDE_MODEL_LATE_DIALOG_POLL_S = 2.0


# Settle delay between keystrokes when driving Codex TUI popups. The
# slash-command menu, the /permissions popup, and the Full Access confirm
# sub-dialog are each drawn asynchronously; without a pause the next key races
# ahead (e.g. Enter arrives before the menu commits, so the command never
# submits).
_CODEX_POPUP_RENDER_S = 0.7


# Budget for confirming an approval switch actually landed. Codex echoes
# "Permissions updated to <label>" once the popup applies; we poll the pane for
# it so a keystroke that didn't apply (e.g. a slow-rendering popup) fails loud
# instead of the label claiming a mode the TUI never entered.
_CODEX_PERMISSION_CONFIRM_BUDGET_S = 4.0


# Budget for the /permissions popup to render its option rows before we read
# them to find the target preset's menu digit. The popup can be slow to draw
# mid-session (a busy TUI, MCP still starting), so give it room; if it still
# can't be read we fall back to the preset's conventional menu position rather
# than failing the switch. Which rows the popup lists is codex-config-dependent
# (Read Only appears only with a read-only permission profile), so the digit is
# read from the live popup when possible rather than hardcoded.
_CODEX_PERMISSION_MENU_BUDGET_S = 5.0
_CODEX_SETTINGS_READY_POLL_S = 0.1
_CODEX_SETTINGS_CLOSE_TIMEOUT_S = 1.0
# Older servers read any reply as a confirmed result, so outlast their
# 20-second forward instead of reporting an unconfirmed timeout.
_LEGACY_SERVER_UPDATE_TIMEOUT_S = 30.0


class _CodexNativeBridgeStateForSessionFn(Protocol):
    async def __call__(
        self, conv_id: str, *, action: str, missing_state_log_level: int = logging.WARNING
    ) -> CodexNativeBridgeState | None: ...


class _CodexNativeBridgeStateAndDirForSessionFn(Protocol):
    async def __call__(
        self, conv_id: str, *, action: str, missing_state_log_level: int = logging.WARNING
    ) -> tuple[CodexNativeBridgeState | None, Path]: ...


class _EnsureCommentRelayStartedFn(Protocol):
    async def __call__(
        self,
        session_id: str,
        *,
        bridge_id: str | None = None,
        explicit_bridge_dir: Path | None = None,
        await_notify: bool = False,
        session_labels: Mapping[str, str] | None = None,
        memory_suppressed: bool | None = None,
    ) -> None: ...


class _LoadHistoryAsInputFn(Protocol):
    async def __call__(
        self, session_id: str, drop_item_id: str | None = None
    ) -> list[_JsonObject]: ...


class _PublishTurnStatusFn(Protocol):
    def __call__(
        self,
        conv_id: str,
        status: str,
        error: Mapping[str, object] | None = None,
        *,
        source_error: Mapping[str, object] | None = None,
        response_id: str | None = None,
    ) -> None: ...


class _HandleClaudeNativeCostPopupFn(Protocol):
    async def __call__(
        self, conv_id: str, elicitation_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


class _HandleCodexNativeCostPopupFn(Protocol):
    async def __call__(
        self, conv_id: str, elicitation_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


class _HandleCodexNativePlanModeChangeFn(Protocol):
    async def __call__(self, conv_id: str, *, enabled: bool) -> Response: ...


class _HandleCodexNativeSettingsUpdateFn(Protocol):
    async def __call__(
        self,
        conv_id: str,
        settings: _JsonObject,
        *,
        legacy_server: bool = False,
        allow_cold_start: bool = False,
    ) -> Response: ...


class _HandleOpencodeNativeBlockedNoticeFn(Protocol):
    async def __call__(
        self, conv_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


class _HandleOpencodeNativeCostPopupFn(Protocol):
    async def __call__(
        self, conv_id: str, elicitation_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


@dataclasses.dataclass(frozen=True)
class NativeControls:
    """Native-harness control handlers the runner app's event dispatch calls."""

    codex_native_model_options: Callable[[str], Coroutine[Any, Any, list[_JsonObject]]]
    handle_claude_native_btw_dismiss: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_native_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_native_cost_popup: _HandleClaudeNativeCostPopupFn
    handle_claude_native_effort_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_claude_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_claude_native_permission_mode_change: Callable[
        [str, str | None, bool], Coroutine[Any, Any, Response]
    ]
    handle_claude_native_run_in_background: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_sdk_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_sdk_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_codex_native_approval_mode_change: Callable[[str, str], Coroutine[Any, Any, Response]]
    handle_codex_native_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_codex_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_codex_native_cost_popup: _HandleCodexNativeCostPopupFn
    handle_codex_native_plan_mode_change: _HandleCodexNativePlanModeChangeFn
    handle_codex_native_settings_update: _HandleCodexNativeSettingsUpdateFn
    handle_cursor_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_cursor_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_devin_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_devin_native_effort_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_devin_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_devin_native_permission_mode_change: Callable[
        [str, str | None], Coroutine[Any, Any, Response]
    ]
    handle_hermes_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_kiro_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_opencode_native_blocked_notice: _HandleOpencodeNativeBlockedNoticeFn
    handle_opencode_native_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_opencode_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_opencode_native_cost_popup: _HandleOpencodeNativeCostPopupFn
    handle_opencode_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_pi_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_pi_native_effort_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_pi_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_qwen_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    is_sdk_compact_body: Callable[[dict[str, Any]], bool]
    opencode_native_model_options: Callable[[str], Coroutine[Any, Any, list[_JsonObject]]]
    teardown_session_terminals: Callable[[str], Coroutine[Any, Any, None]]


def build_native_controls(
    *,
    _active_turns: dict[str, asyncio.Task[None] | None],
    _background_tasks: set[asyncio.Task[Any]],
    _begin_turn_slot: Callable[[str], None],
    _claude_model_options_rows: dict[str, tuple[float, list[dict[str, object]]]],
    _codex_native_bridge_state_for_session: _CodexNativeBridgeStateForSessionFn,
    _codex_native_bridge_state_and_dir_for_session: _CodexNativeBridgeStateAndDirForSessionFn,
    _codex_terminal_ensure_locks: dict[str, asyncio.Lock],
    _ensure_comment_relay_started: _EnsureCommentRelayStartedFn,
    _ensure_native_terminal_for_turn: Callable[[str, str | None], Coroutine[Any, Any, None]],
    _fetch_session_model_override: Callable[[str], Coroutine[Any, Any, str | None]],
    _ingest_cond: dict[str, asyncio.Condition],
    _ingest_next_seq: dict[str, int],
    _ingest_now_serving: dict[str, int],
    _load_history_as_input: _LoadHistoryAsInputFn,
    _model_dialog_watchers: set[asyncio.Task[None]],
    _native_cost_popup_config_file: Callable[[str, str], Coroutine[Any, Any, Path]],
    _native_pane_status: dict[str, str],
    _opencode_terminal_ensure_locks: dict[str, asyncio.Lock],
    _publish_event: Callable[[str, Mapping[str, object]], None],
    _publish_turn_status: _PublishTurnStatusFn,
    _release_session_harness: Callable[[str], Coroutine[Any, Any, None]],
    _resolve_session_agent_spec: Callable[[str], Coroutine[Any, Any, AgentSpec | None]],
    _resolve_session_claude_launch_config: Callable[
        [str], Coroutine[Any, Any, ClaudeNativeUcodeConfig | None]
    ],
    _run_turn_bg: Callable[[_JsonObject, str], Coroutine[Any, Any, None]],
    _sdk_compact_inprogress: set[str],
    _session_cursor_model_names: dict[str, dict[str, str]],
    _session_harness_name: Callable[[str], str | None],
    _session_histories: dict[str, list[_JsonObject]],
    _session_message_buffers: dict[str, list[dict[str, Any]]],
    _session_reasoning_effort: dict[str, str],
    _session_spec_cache: dict[str, _SpecEntry | None],
    resource_registry: SessionResourceRegistry,
    server_client: httpx.AsyncClient,
) -> NativeControls:
    """Build the native-harness control handlers over the runner app's session state.

    The keyword arguments are the runner app's shared session state and helpers.
    """
    # Weak values drop idle sessions, so a holder must keep its lock in a local.
    _codex_settings_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
        weakref.WeakValueDictionary()
    )
    _claude_default_watches: dict[Path, tuple[SavedDefaultGuard, asyncio.Task[None]]] = {}
    _claude_default_locks: weakref.WeakValueDictionary[Path, asyncio.Lock] = (
        weakref.WeakValueDictionary()
    )

    async def _handle_codex_native_settings_update(
        conv_id: str,
        settings: _JsonObject,
        *,
        legacy_server: bool = False,
        allow_cold_start: bool = False,
    ) -> Response:
        if not settings:
            return Response(status_code=204)
        lock = _codex_settings_locks.get(conv_id)
        if lock is None:
            lock = _codex_settings_locks[conv_id] = asyncio.Lock()
        # The lock also covers the public mirror so the server sees efforts in apply order.
        async with lock:
            response, resolved = await _apply_codex_native_settings_update(
                conv_id, settings, legacy_server=legacy_server, allow_cold_start=allow_cold_start
            )
            if "effort" in settings and (
                response.status_code == 504 or (legacy_server and response.status_code == 503)
            ):
                # The server keeps this selection, so the next turn applies it; a
                # resolved Default must stay explicit, as Codex reads null as unchanged.
                effort = resolved.get("effort", settings["effort"])
                if isinstance(effort, str) and effort:
                    _session_reasoning_effort[conv_id] = effort
                else:
                    _session_reasoning_effort.pop(conv_id, None)
            return response

    def _unmirrored_codex_settings(bridge_dir: Path) -> dict[str, str]:
        """Return applied settings the config still lacks, retrying their writes."""
        from omnigent.harnesses.codex_native.bridge import (
            mirror_applied_codex_settings,
            read_unmirrored_codex_settings,
        )

        # Any later rewrite, such as a terminal switch, makes the config current.
        pending = read_unmirrored_codex_settings(bridge_dir)
        if pending:
            for key in mirror_applied_codex_settings(bridge_dir, pending):
                _logger.warning("Could not mirror pending Codex %s in %s", key, bridge_dir)
        return pending

    async def _wait_for_codex_bridge_for_settings(
        conv_id: str,
    ) -> CodexNativeBridgeState | None:
        """Wait for a created terminal to publish its owned bridge."""
        from omnigent.harnesses.codex_native.bridge import read_bridge_state

        terminal_registry = resource_registry.terminal_registry
        state, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
            conv_id, action="settings update", missing_state_log_level=logging.DEBUG
        )
        if state is not None or terminal_registry is None:
            return state
        # Fresh launches publish asynchronously. Poll the resolved directory so
        # waiting never repeats the server label lookup or starts another pane.
        while terminal_registry.get(conv_id, "codex", "main") is not None:
            state = read_bridge_state(bridge_dir)
            if state is not None:
                return state if state.session_id == conv_id else None
            await asyncio.sleep(_CODEX_SETTINGS_READY_POLL_S)
        return None

    async def _ready_codex_bridge_for_settings(conv_id: str) -> CodexNativeBridgeState | None:
        """Bound cold terminal creation separately from its thread-discovery wait."""
        from omnigent.entities.session_resources import terminal_resource_id

        terminal_registry = resource_registry.terminal_registry
        if terminal_registry is not None:
            # A picker change is client activity. Serialize with reaping before
            # ensuring so an in-flight reap finishes before we recover its pane.
            lock = _codex_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock())
            async with asyncio.timeout(_CODEX_SETTINGS_READY_TIMEOUT_S), lock:
                terminal = terminal_registry.get(conv_id, "codex", "main")
                if terminal is not None and (
                    resource_registry.terminal_resource_role(
                        conv_id, terminal_resource_id("codex", "main")
                    )
                    == CODEX_NATIVE_TERMINAL_ROLE
                ):
                    terminal.note_client_interaction()
            await asyncio.wait_for(
                _ensure_native_terminal_for_turn(conv_id, "codex-native"),
                timeout=_CODEX_SETTINGS_LAUNCH_TIMEOUT_S,
            )
            if terminal_registry.get(conv_id, "codex", "main") is None:
                return None
        return await asyncio.wait_for(
            _wait_for_codex_bridge_for_settings(conv_id),
            timeout=_CODEX_SETTINGS_READY_TIMEOUT_S,
        )

    async def _close_unreachable_owned_codex(
        conv_id: str,
        state: CodexNativeBridgeState,
        bridge_dir: Path,
        failed_backend: CodexNativeAppServer | None,
    ) -> bool:
        """Retire the same stopped, owned launch whose listener refused this connection."""
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.harnesses.codex_native.bridge import read_bridge_state
        from omnigent.runner.native.orchestration import (
            _AUTO_CODEX_APP_SERVERS,
            teardown_codex_native_app_server,
        )

        registry = resource_registry.terminal_registry
        if registry is None:
            return False
        lock = _codex_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock())
        async with lock:
            if (
                resource_registry.terminal_resource_role(
                    conv_id, terminal_resource_id("codex", "main")
                )
                != CODEX_NATIVE_TERMINAL_ROLE
                or read_bridge_state(bridge_dir) != state
            ):
                return False
            backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
            if backend is None or backend is not failed_backend:
                return False
            if backend.bridge_dir != bridge_dir or (
                backend.proc is not None and backend.proc.returncode is None
            ):
                return False
            _logger.info(
                "Recreating unreachable owned Codex backend before settings update for session=%s",
                conv_id,
                extra={"session_id": conv_id},
            )
            await teardown_codex_native_app_server(conv_id)
            await registry.close(conv_id, "codex", "main")
            return True

    async def _apply_codex_native_settings_update(
        conv_id: str,
        settings: _JsonObject,
        *,
        legacy_server: bool,
        allow_cold_start: bool = False,
        ready_deadline: float | None = None,
        retry_unreachable: bool = True,
    ) -> tuple[Response, _JsonObject]:
        """Apply *settings* and return the response with the settings as resolved."""
        from omnigent.harnesses.codex_native.app_server import (
            CodexAppServerResponseError,
            client_for_transport,
            resolve_codex_effort_for_model,
        )
        from omnigent.harnesses.codex_native.bridge import (
            bridge_dir_for_codex_home,
            mirror_applied_codex_settings,
            read_codex_config_effort,
            read_codex_config_model,
        )
        from omnigent.runner.native.orchestration import _AUTO_CODEX_APP_SERVERS
        from omnigent.runner.turn_routing import SETTINGS_UPDATE_TIMEOUT_S
        from omnigent.util.reasoning_effort import effort_for_model_switch

        if ready_deadline is None:
            # Only an explicit capability promises enough forward time for cold startup.
            # Older rollback-aware servers still have a 40-second total budget.
            ready_deadline = (
                asyncio.get_running_loop().time()
                + _CODEX_SETTINGS_READY_TIMEOUT_S
                + (
                    _CODEX_SETTINGS_LAUNCH_TIMEOUT_S
                    if allow_cold_start and not legacy_server
                    else 0
                )
            )
        backend_before_ready = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        process_before_ready = getattr(backend_before_ready, "proc", None)
        try:
            state = await asyncio.wait_for(
                _ready_codex_bridge_for_settings(conv_id),
                timeout=ready_deadline - asyncio.get_running_loop().time(),
            )
        except TimeoutError:
            # A cold relaunch can outlast the budget. The next web turn applies the
            # persisted selection, so report it unconfirmed instead of refusing it.
            _logger.warning(
                "Codex-native runtime was not ready for settings update for session=%s; "
                "the next turn applies it",
                conv_id,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=504,
                content={
                    "error": "codex_native_settings_update_timeout",
                    "detail": "Codex was still starting; the next turn applies the settings.",
                },
            ), settings
        if state is None:
            # No loaded Codex bridge means nothing applied the settings; a
            # silent 204 here would let the caller claim a switch the
            # app-server never saw.
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": "Codex-native settings update requires a loaded Codex bridge.",
                },
            ), settings

        backend_after_ready = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        if backend_after_ready is not backend_before_ready or (
            getattr(backend_after_ready, "proc", None) is not process_before_ready
        ):
            # Readiness already launched a replacement; keep one recovery per request.
            retry_unreachable = False

        bridge_dir = bridge_dir_for_codex_home(Path(state.codex_home))
        settings = dict(settings)
        model = None
        unmirrored: dict[str, str] = {}
        if "model" in settings or "effort" in settings:
            # A failed config write must not make the stale value the next update's base.
            # The record takes a cross-process file lock, so keep it off the event loop.
            unmirrored = await asyncio.to_thread(_unmirrored_codex_settings, bridge_dir)
            model = (
                settings.get("model")
                or unmirrored.get("model")
                or read_codex_config_model(bridge_dir)
            )
        if "effort" in settings and settings["effort"] is None and not isinstance(model, str):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_input",
                    "detail": "Codex effort reset requires a current model",
                },
            ), settings
        if isinstance(settings.get("effort"), str) and not isinstance(model, str):
            _logger.warning(
                "Codex-native effort change without a known model skips validation for session=%s",
                conv_id,
                extra={"session_id": conv_id},
            )
        codex_client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native-runner",
        )
        failed_backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        try:
            try:
                await asyncio.wait_for(
                    codex_client.connect(),
                    timeout=SETTINGS_UPDATE_TIMEOUT_S,
                )
            except (ConnectionRefusedError, FileNotFoundError):
                if not retry_unreachable:
                    raise
                # No settings request was sent. Recreate this owned launch once,
                # sharing the original readiness budget with cleanup and startup.
                retired = await asyncio.wait_for(
                    _close_unreachable_owned_codex(conv_id, state, bridge_dir, failed_backend),
                    timeout=ready_deadline - asyncio.get_running_loop().time(),
                )
                if not retired:
                    raise
                return await _apply_codex_native_settings_update(
                    conv_id,
                    settings,
                    legacy_server=legacy_server,
                    ready_deadline=ready_deadline,
                    retry_unreachable=False,
                )
            if "model" in settings or "effort" in settings:
                # Only an absent key inherits config; null selects the model's default.
                effort = (
                    settings["effort"]
                    if "effort" in settings
                    else unmirrored.get("effort") or read_codex_config_effort(bridge_dir)
                )
                if (
                    "model" in settings
                    and "effort" not in settings
                    and isinstance(model, str)
                    and effort is None
                ):
                    effort = effort_for_model_switch(None, model)
                    if effort is not None:
                        settings["effort"] = effort
                if isinstance(model, str) and (
                    isinstance(effort, str) or ("effort" in settings and effort is None)
                ):
                    resolved = await resolve_codex_effort_for_model(
                        codex_client, effort, model, transport=state.socket_path
                    )
                    settings["effort"] = resolved
            update_pending = False
            try:
                async with asyncio.timeout(
                    _LEGACY_SERVER_UPDATE_TIMEOUT_S if legacy_server else SETTINGS_UPDATE_TIMEOUT_S
                ):
                    params = {"threadId": state.thread_id, **settings}
                    update_pending = True
                    try:
                        await codex_client.request("thread/settings/update", params)
                    except CodexAppServerResponseError as exc:
                        if (
                            exc.code != -32600
                            or exc.message != f"thread not found: {state.thread_id}"
                        ):
                            raise
                        # This rejection confirms nothing applied. Resume the
                        # saved thread and retry once within the same budget.
                        update_pending = False
                        await codex_client.request(
                            "thread/resume", {"threadId": state.thread_id, "excludeTurns": True}
                        )
                        update_pending = True
                        await codex_client.request("thread/settings/update", params)
            except TimeoutError:
                if not update_pending:
                    raise
                # Codex may still apply the update, so this is not a refusal.
                _logger.warning(
                    "Codex-native thread/settings/update timed out for session=%s",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return JSONResponse(
                    status_code=504,
                    content={
                        "error": "codex_native_settings_update_timeout",
                        "detail": "Codex did not confirm the settings update in time.",
                    },
                ), settings
        except Exception as exc:
            _logger.warning(
                "Codex-native thread/settings/update failed for session=%s thread=%s settings=%s",
                conv_id,
                state.thread_id,
                sorted(settings),
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="codex-native settings update"
                    ),
                },
            ), settings
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    codex_client.close(), timeout=_CODEX_SETTINGS_CLOSE_TIMEOUT_S
                )
        applied: dict[str, str] = {}
        model = settings.get("model")
        if isinstance(model, str):
            applied["model"] = model
        effort = settings.get("effort")
        if isinstance(effort, str) and effort:
            _session_reasoning_effort[conv_id] = effort
            applied["effort"] = effort
        if applied:
            failed = await asyncio.to_thread(mirror_applied_codex_settings, bridge_dir, applied)
            for key in failed:
                _logger.warning("Could not mirror Codex %s for session=%s", key, conv_id)
        if isinstance(effort, str) and effort:
            # Codex emits no settings notification when normalization leaves
            # its effort unchanged, so confirm the applied value explicitly.
            if server_client is not None:
                try:
                    mirrored = await server_client.post(
                        f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/events",
                        json={
                            "type": "external_reasoning_effort_change",
                            "data": {"reasoning_effort": effort},
                        },
                        timeout=5.0,
                    )
                    if mirrored.status_code >= 400:
                        _logger.warning(
                            "Could not mirror applied Codex effort for session=%s: HTTP %s",
                            conv_id,
                            mirrored.status_code,
                        )
                except (httpx.HTTPError, ConnectionError, DatabricksAuthError):
                    _logger.warning(
                        "Could not mirror applied Codex effort for session=%s",
                        conv_id,
                        exc_info=True,
                    )
        return Response(status_code=204), settings

    async def _codex_native_model_and_effort_for_settings_update(
        conv_id: str,
    ) -> tuple[str | None, str | None]:
        model: str | None = None
        effort: str | None = None
        if server_client is not None:
            try:
                resp = await server_client.get(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                    params=_SESSION_METADATA_PARAMS,
                    timeout=10.0,
                )
                if resp.status_code == 200:
                    snapshot = resp.json()
                    if isinstance(snapshot, dict):
                        # ``llm_model`` is the harness's own report — the model
                        # the pane is actually on. ``model_override`` is only a
                        # request and may predate a relaunch or an unconfirmed
                        # switch, so it is the fallback, not the lead: a
                        # plan-mode toggle must re-assert the pane's real
                        # model, never resurrect a stale ask.
                        raw_model = snapshot.get("llm_model") or snapshot.get("model_override")
                        if isinstance(raw_model, str) and raw_model.strip():
                            model = raw_model.strip()
                        raw_effort = snapshot.get("reasoning_effort")
                        if isinstance(raw_effort, str) and raw_effort.strip():
                            effort = raw_effort.strip()
            except (httpx.HTTPError, RuntimeError, ValueError):
                _logger.warning(
                    "Codex-native plan-mode update could not fetch session snapshot for %s",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )

        if model is None:
            model = _codex_native_model_from_spec(_session_spec_cache.get(conv_id))
        return model, effort

    async def _handle_codex_native_plan_mode_change(
        conv_id: str,
        *,
        enabled: bool,
    ) -> Response:
        state = await _codex_native_bridge_state_for_session(conv_id, action="plan-mode update")
        if state is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": "Codex-native plan-mode update requires a loaded Codex bridge.",
                },
            )
        model, effort = await _codex_native_model_and_effort_for_settings_update(conv_id)
        if model is None:
            _logger.warning(
                "Codex-native plan-mode update skipped for %s: current model is unknown",
                conv_id,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": "Codex-native plan-mode update requires a current model.",
                },
            )
        # A non-null developer_instructions here replaces the mode's built-in
        # prompt; the agent's instructions already ride the additive config key.
        return await _handle_codex_native_settings_update(
            conv_id,
            {
                "collaborationMode": {
                    "mode": "plan" if enabled else "default",
                    "settings": {
                        "model": model,
                        "reasoning_effort": effort,
                        "developer_instructions": None,
                    },
                },
            },
        )

    async def _handle_codex_native_approval_mode_change(
        conv_id: str,
        mode: str,
    ) -> Response:
        # Codex switches approval stance through its own /permissions popup, not
        # thread/settings/update (that RPC drives model/effort but no-ops for
        # approval). So drive the popup by keystroke into the codex tmux pane —
        # the same channel /compact uses — reading the popup to find the preset's
        # menu digit (row positions vary by codex build/platform, so we discover
        # it rather than hardcode it) and confirming Codex echoed the switch.
        from omnigent.codex_approval_modes import codex_permission_preset

        preset = codex_permission_preset(mode)
        if preset is None:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_input",
                    "detail": f"Unknown codex approval mode {mode!r}",
                },
            )
        registry = resource_registry.terminal_registry
        instance = registry.get(conv_id, "codex", "main") if registry is not None else None
        if instance is None or not instance.running:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_failed",
                    "detail": "Codex terminal is not running; reconnect first.",
                },
            )
        state = await _codex_native_bridge_state_for_session(
            conv_id, action="approval mode change", missing_state_log_level=logging.DEBUG
        )
        if state is not None and state.active_turn_id is not None:
            # Codex disables /permissions while a turn runs, and the Escape that
            # opens it would interrupt that turn and drop the message it carries.
            return JSONResponse(
                status_code=409,
                content={
                    "error": "codex_native_approval_mode_busy",
                    "detail": (
                        "Codex is working on a turn. Change the approval mode after "
                        "it finishes, or stop the turn first."
                    ),
                },
            )
        try:
            offered = await asyncio.to_thread(
                _inject_codex_permission_mode,
                str(instance.socket_path),
                instance.tmux_target,
                label=preset.label,
                needs_confirm=preset.needs_confirm,
            )
            # Confirm the switch landed before reporting success — the injection
            # is otherwise fire-and-forget, so a slow-rendering popup would leave
            # the label claiming a mode the TUI never entered.
            confirmed = offered and await asyncio.to_thread(
                _codex_permission_mode_confirmed,
                str(instance.socket_path),
                instance.tmux_target,
                preset.label,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="codex-native approval mode change"
                    ),
                },
            )
        if not offered:
            # The popup was read but had no row for this preset. Codex lists Read
            # Only only when the session runs with a read-only permission profile,
            # so point the user at the reachable path instead of a phantom switch.
            if preset.value == "read-only":
                detail = (
                    "Codex's /permissions popup doesn't offer Read Only on this "
                    "platform — Codex lists it only on Windows or when a permission "
                    "profile is active. To run read-only, start a new session in "
                    "read-only mode."
                )
            else:
                detail = (
                    f"Codex's /permissions popup on this session doesn't offer {preset.label!r}."
                )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_unsupported",
                    "detail": detail,
                },
            )
        if not confirmed:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_failed",
                    "detail": (
                        f"Codex didn't confirm the switch to {preset.label!r} within "
                        f"{_CODEX_PERMISSION_CONFIRM_BUDGET_S:g}s; please try again."
                    ),
                },
            )
        return JSONResponse(status_code=200, content={"approval_mode": preset.value})

    async def _codex_native_model_options(
        conv_id: str, *, retry_unreachable: bool = True
    ) -> list[_JsonObject]:
        from omnigent.harnesses.codex_native.app_server import (
            client_for_transport,
            list_codex_model_options,
            mark_launch_default,
        )
        from omnigent.harnesses.codex_native.bridge import read_codex_home_config_model
        from omnigent.runner.native.orchestration import _AUTO_CODEX_APP_SERVERS

        state, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
            conv_id,
            action="model options",
            missing_state_log_level=logging.DEBUG,
        )
        if state is None:
            raise _CodexNativeModelOptionsNotReady("Codex-native model options are not ready yet.")

        codex_client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native-runner",
        )
        failed_backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        try:
            try:
                await codex_client.connect()
            except (ConnectionRefusedError, FileNotFoundError):
                if not retry_unreachable:
                    raise
                # Only retire the same stopped, owned launch. Its replacement and
                # the one catalog retry share a single recovery budget.
                async with asyncio.timeout(_CODEX_SETTINGS_READY_TIMEOUT_S):
                    if not await _close_unreachable_owned_codex(
                        conv_id, state, bridge_dir, failed_backend
                    ):
                        raise
                    if await _ready_codex_bridge_for_settings(conv_id) is None:
                        raise _CodexNativeModelOptionsNotReady(
                            "Codex-native model options are not ready yet."
                        ) from None
                    return await _codex_native_model_options(conv_id, retry_unreachable=False)
            rows = await list_codex_model_options(codex_client)
        finally:
            with contextlib.suppress(Exception):
                await codex_client.close()
        active_model = await asyncio.to_thread(
            read_codex_home_config_model,
            Path(state.codex_home),
        )
        marked = mark_launch_default(rows, active_model)
        # Write the live account rows back to the shared catalog store so the
        # pre-launch picker converges to account truth after the first
        # session — keeping the SHAPE's stored default (a session's own pin
        # must not become the host-wide default).
        asyncio.get_running_loop().create_task(
            _write_back_codex_catalog(conv_id, [dict(row) for row in rows])
        )
        return marked

    async def _write_back_codex_catalog(session_id: str, rows: list[_JsonObject]) -> None:
        try:
            from omnigent.harnesses.codex_native.app_server import (
                codex_catalog_fingerprint,
                mark_launch_default,
                resolve_native_codex_launch,
            )
            from omnigent.models import model_catalog_store

            spec = await _resolve_session_agent_spec(session_id)
            if spec is None:
                return
            launch = await asyncio.to_thread(resolve_native_codex_launch, model=None, spec=spec)
            # Keying reads the Codex config and binary; keep that disk I/O off the loop.
            fingerprint = await asyncio.to_thread(codex_catalog_fingerprint, launch)
            stored = await asyncio.to_thread(
                model_catalog_store.read_catalog, "codex-native", fingerprint
            )
            stored_default = next(
                (row.get("id") for row in stored or [] if row.get("isDefault") is True),
                None,
            )
            shaped = mark_launch_default(
                rows, stored_default if isinstance(stored_default, str) else None
            )
            await asyncio.to_thread(
                model_catalog_store.write_catalog, "codex-native", fingerprint, shaped
            )
        except Exception:
            _logger.debug(
                "codex model-catalog write-back skipped",
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _handle_pi_native_effort_change(
        conv_id: str,
        effort: str | None,
    ) -> Response:
        from omnigent.harnesses.pi_native.bridge import (
            bridge_dir_for_session_id,
            enqueue_thinking_level_change,
        )
        from omnigent.util.reasoning_effort import to_pi_thinking_level

        if effort is None or not effort.strip():
            return Response(status_code=204)
        thinking = to_pi_thinking_level(effort)
        try:
            await asyncio.to_thread(
                enqueue_thinking_level_change,
                bridge_dir_for_session_id(conv_id),
                thinking,
            )
        except OSError as exc:
            _logger.warning(
                "Pi-native effort change failed for session=%s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "pi_native_effort_failed",
                    "detail": _client_safe_error_detail(exc, context="pi-native effort change"),
                },
            )
        return Response(status_code=204)

    async def _handle_pi_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.pi_native.bridge import (
            bridge_dir_for_session_id,
            enqueue_model_change,
        )
        from omnigent.util.reasoning_effort import to_pi_thinking_level

        if model is None or not model.strip():
            return Response(status_code=204)
        effort = _session_reasoning_effort.get(conv_id)
        try:
            await asyncio.to_thread(
                enqueue_model_change,
                bridge_dir_for_session_id(conv_id),
                model.strip(),
                thinking_level=to_pi_thinking_level(effort) if effort else None,
            )
        except OSError as exc:
            _logger.warning(
                "Pi-native model change failed for session=%s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "pi_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="pi-native model change"),
                },
            )
        return Response(status_code=204)

    async def _teardown_session_terminals(conv_id: str) -> None:
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event

        terminal_registry = resource_registry.terminal_registry
        if terminal_registry is None:
            return
        terminals = [
            (entry.terminal_name, entry.session_key)
            for entry in terminal_registry.list_for_conversation(conv_id)
        ]
        for terminal_name, session_key in terminals:
            terminal_id = terminal_resource_id(terminal_name, session_key)
            try:
                await resource_registry.close_terminal(conv_id, terminal_id)
            except (RuntimeError, OSError):
                _logger.warning(
                    "Failed to close terminal %s for session %s during stop",
                    terminal_id,
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
            _publish_terminal_deleted_event(
                conversation_id=conv_id,
                terminal_name=terminal_name,
                session_key=session_key,
                publish_event=_publish_event,
            )

    async def _handle_claude_native_permission_mode_change(
        conv_id: str,
        mode: str | None,
        extended_tui_timeout: bool,
    ) -> Response:
        """
        Switch a live claude-native session's permission mode.

        Claude Code can only set the mode at launch (``--permission-mode``)
        or from its own shift+tab cycle, so the bridge drives that cycle
        and verifies the pane landed on *mode*. A 200 carries the mode now
        rendered, which the Omnigent server persists as the session's
        current mode.
        """
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            set_permission_mode,
        )

        if mode is None or not mode.strip():
            return Response(status_code=204)
        # Older servers stop waiting after five seconds. Never cycle the pane
        # once they have given up on a switch hidden behind a paste hint.
        deadline = _ClaudeControlDeadline(budget_s=None if extended_tui_timeout else 4.0)
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        try:
            settled = await _drive_claude_pane(
                deadline,
                set_permission_mode,
                bridge_dir,
                mode=mode.strip(),
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_permission_mode_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="claude-native permission mode change"
                    ),
                },
            )
        return JSONResponse(status_code=200, content={"permission_mode": settled})

    async def _handle_claude_native_btw_dismiss(conv_id: str) -> Response:
        """
        Close a live claude-native session's ``/btw`` overlay from the web UI.

        The reader dismissed the transient side-chat overlay in the web view;
        mirror that to the terminal by sending Escape to the pane — but only
        when the ``/btw`` overlay is actually on screen (the bridge guards on
        this), because a blind Escape on the bare composer would cancel an
        in-flight turn. Best-effort: the overlay also auto-dismisses on the
        next injected message, so a miss is harmless.
        """
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            dismiss_btw_overlay,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await asyncio.to_thread(dismiss_btw_overlay, bridge_dir)
        except (RuntimeError, ValueError):
            # Nothing to recover: the pane overlay closes on the next inject.
            return Response(status_code=204)
        return Response(status_code=200)

    async def _handle_claude_native_run_in_background(conv_id: str) -> Response:
        """
        Move a claude-native session's running tasks to the background from Chat.

        Sends Claude Code's own Ctrl+B to the pane, as the terminal view does.
        A pane with nothing running ignores the key, so it needs no guard.
        """
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            inject_run_in_background,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await asyncio.to_thread(inject_run_in_background, bridge_dir, timeout_s=1.0)
        except (RuntimeError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_run_in_background_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="claude-native run in background"
                    ),
                },
            )
        return Response(status_code=200)

    async def _prepare_claude_native_pane_for_injection(
        conv_id: str,
        bridge_dir: Path,
    ) -> None:
        """Heal a dead-but-registered Claude pane before typing into it.

        Registry membership is not liveness: a pane whose tmux server died
        without ``close()`` stays registered advertising a socket that is
        gone, so anything typed into it fails: tmux cannot connect, or the pane
        never renders. ``_ensure_native_terminal_for_turn`` already probes and
        recreates such an entry, so it is reused rather than growing a second
        recovery path.

        Only a recreate waits for :func:`claude_pane_ready`, because only a
        recreate reboots the TUI (via ``--resume``) with no input box yet.
        That is what the ``is_alive()`` probe distinguishes. On a LIVE pane the
        one thing that reports "not ready" is a surface occupying the composer
        (shell mode, the ctrl+r search, a hand-opened picker), which this poll
        has no way to clear: ``inject_slash_command`` reclaims the composer
        itself in ``_restore_occupied_input``. Waiting here would stall the
        case inject already handles for the whole budget, then inject anyway.
        A live pane that is still booting (a session woken just before the
        change) is likewise left to the prompt wait inside the injection.

        No terminal registry means there is nothing to heal, and a recreate that
        produced no pane is not waited on either (inject keeps its own short
        advertisement timeout in both cases).
        """
        from omnigent.harnesses.claude_native.bridge import claude_pane_ready

        terminal_registry = resource_registry.terminal_registry if resource_registry else None
        if terminal_registry is None:
            return
        terminal_name = native_terminal_name("claude-native")
        if terminal_name is None:
            return
        # This probe duplicates the ensure path's own detection on purpose: its
        # only job is to decide whether the readiness poll below runs at all.
        instance = terminal_registry.get(conv_id, terminal_name, "main")
        if instance is not None and await instance.is_alive():
            # A live pane can still lack its tmux advertisement or hold a stale
            # one; restore it so the inject below does not time out.
            await asyncio.to_thread(
                _readvertise_live_claude_tmux_target,
                bridge_dir,
                instance,
                terminal_registry=terminal_registry,
                session_id=conv_id,
            )
            return
        await _ensure_native_terminal_for_turn(conv_id, "claude-native")
        if terminal_registry.get(conv_id, terminal_name, "main") is None:
            # The ensure swallows its own failures, so an unregistered pane here
            # means nothing was created and nothing is booting. Waiting cannot
            # help; let the injection fail fast as it did before.
            return
        deadline = time.monotonic() + _CLAUDE_PANE_READY_TIMEOUT_S
        while True:
            if await asyncio.to_thread(claude_pane_ready, bridge_dir):
                return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(_CLAUDE_PANE_READY_POLL_S)
        # Let the injection report its own failure, as it did before this heal
        # existed. Logged, else a pane that recreates but never boots is
        # indistinguishable from a plain slow request.
        _logger.warning(
            "claude-native pane not ready %ss after re-create for session=%s; injecting anyway",
            _CLAUDE_PANE_READY_TIMEOUT_S,
            conv_id,
            extra={"session_id": conv_id},
        )

    async def _handle_claude_native_effort_change(
        conv_id: str,
        effort: str | None,
    ) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            EFFORT_DIALOG_HINT,
            bridge_dir_for_bridge_id,
            inject_slash_command,
        )
        from omnigent.util.reasoning_effort import CLAUDE_EFFORTS

        if effort is None or effort not in CLAUDE_EFFORTS:
            return Response(status_code=204)
        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        command = f"/effort {effort}"
        watch = await _keep_saved_default(conv_id, effort, "effort")
        submit_started = threading.Event()
        try:
            # An effort switch invalidates the prompt cache on a session with
            # history, so Claude Code asks to confirm; the chat UI cannot render
            # that TUI dialog, so answer it by its own title.
            await _drive_claude_pane(
                deadline,
                inject_slash_command,
                bridge_dir,
                command=command,
                timeout_s=1.0,
                ready_timeout_s=min(_CLAUDE_CONTROL_PROMPT_WAIT_S, deadline.remaining_s()),
                auto_confirm=True,
                confirm_hint=EFFORT_DIALOG_HINT,
                submit_started=submit_started,
            )
        except asyncio.CancelledError:
            if not submit_started.is_set():
                await _stop_saved_default(watch)
            raise
        except (RuntimeError, ValueError, OSError) as exc:
            # Enter may already have applied the switch before confirmation failed.
            if not submit_started.is_set():
                await _stop_saved_default(watch)
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_effort_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="claude-native effort change"
                    ),
                },
            )
        return Response(status_code=204)

    async def _stop_saved_default(
        watch: tuple[SavedDefaultGuard, asyncio.Task[None]] | None,
    ) -> None:
        if watch is not None:
            guard, task = watch
            try:
                if await asyncio.to_thread(guard.end, only_self=True):
                    return
            except Exception:
                _logger.warning("Couldn't retire the cancelled Claude switch", exc_info=True)
                if guard._switch_ids - {guard._id}:
                    return
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _keep_saved_default(
        conv_id: str,
        value: str,
        kind: str,
        *,
        expected_models: set[str] | None = None,
        unmarked_models: set[str] | None = None,
        bound_model: bool = False,
    ) -> tuple[SavedDefaultGuard, asyncio.Task[None]] | None:
        # Finish startup before retiring only the cancelled request's switch.
        start = asyncio.create_task(
            _start_saved_default(
                conv_id,
                value,
                kind,
                expected_models=expected_models,
                unmarked_models=unmarked_models,
                bound_model=bound_model,
            )
        )
        _background_tasks.add(start)
        start.add_done_callback(_background_tasks.discard)
        try:
            return await asyncio.shield(start)
        except asyncio.CancelledError:
            await _stop_saved_default(await asyncio.shield(start))
            raise

    async def _start_saved_default(
        conv_id: str,
        value: str,
        kind: str,
        *,
        expected_models: set[str] | None = None,
        unmarked_models: set[str] | None = None,
        bound_model: bool = False,
    ) -> tuple[SavedDefaultGuard, asyncio.Task[None]] | None:
        """Record the person's saved Claude default before a live switch, and watch it.

        The watch starts before the command is typed, since Claude saves the choice as
        soon as it runs. If the guard can't start, the switch goes ahead regardless.
        """
        from filelock import Timeout as FileLockTimeout

        from omnigent.harnesses.claude_native.effort_default import SavedDefaultGuard

        guard: SavedDefaultGuard
        try:
            registry = resource_registry.terminal_registry
            instance = registry.get(conv_id, "claude", "main") if registry is not None else None
            if instance is None or instance.claude_user_settings_path is None:
                from omnigent.process_logging import log_once

                log_once(
                    _logger,
                    logging.DEBUG,
                    "Skipping Claude default guard: no terminal settings path",
                )
                return None
            guard = SavedDefaultGuard(
                value,
                instance.claude_user_settings_path,
                kind=kind,
                expected_models=expected_models,
                unmarked_models=unmarked_models,
                bound_model=bound_model,
            )
            settings_path = guard.settings_path.resolve()
            lock = _claude_default_locks.get(settings_path)
            if lock is None:
                lock = _claude_default_locks[settings_path] = asyncio.Lock()
            async with lock:
                await asyncio.to_thread(guard.begin)
                previous = _claude_default_watches.get(settings_path)
                if previous is not None:
                    previous_guard, previous_task = previous
                    guard.take_over(previous_guard)
                    previous_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await previous_task
                task = asyncio.create_task(guard.watch(), name=f"keep-{kind}-default-{conv_id}")
                _claude_default_watches[settings_path] = guard, task
                _background_tasks.add(task)

                def finished(task: asyncio.Task[None]) -> None:
                    _background_tasks.discard(task)
                    if _claude_default_watches.get(settings_path) == (guard, task):
                        _claude_default_watches.pop(settings_path)

                task.add_done_callback(finished)
                # Enter the watch's try/finally before a command can fail synchronously.
                await asyncio.sleep(0)
                return guard, task
        except (OSError, RuntimeError, ValueError, FileLockTimeout):
            # At worst Claude keeps the choice it saves as the default.
            _logger.warning(
                "A Claude %s switch couldn't keep the saved default", kind, exc_info=True
            )
            return None

    async def _watch_late_model_dialog(
        conv_id: str,
        bridge_dir: Path,
        expected: set[str],
    ) -> None:
        """Answer a ``/model`` confirm dialog that pops after the active turn.

        A mid-turn switch queues in Claude's composer; the confirm dialog
        renders only when the turn settles — potentially minutes after the
        injection's own watch and the request's confirm window. This watcher
        presses Enter ONLY when the model dialog is verifiably on screen
        (never blind), stops as soon as the statusLine reports one of the
        expected spellings, and gives up quietly after its budget — the
        persisted request and the forwarder's verbatim report remain the
        authoritative record either way.
        """
        from omnigent.harnesses.claude_native.bridge import (
            SWITCH_MODEL_DIALOG_HINT,
            confirm_dialog_if_open,
            read_claude_status_model,
        )

        deadline = time.monotonic() + _CLAUDE_MODEL_LATE_DIALOG_BUDGET_S
        while time.monotonic() < deadline:
            try:
                current = await asyncio.to_thread(read_claude_status_model, bridge_dir)
                if current and current in expected:
                    return
                await asyncio.to_thread(
                    confirm_dialog_if_open, bridge_dir, hint=SWITCH_MODEL_DIALOG_HINT
                )
            except Exception:
                _logger.debug(
                    "late model-dialog watch errored for session=%s",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
                return
            await asyncio.sleep(_CLAUDE_MODEL_LATE_DIALOG_POLL_S)
        _logger.info(
            "late model-dialog watch for session=%s ended without a confirmed switch",
            conv_id,
            extra={"session_id": conv_id},
        )

    async def _handle_claude_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            SWITCH_MODEL_DIALOG_HINT,
            ClaudeInjectionCancelled,
            ClaudePromptTimeout,
            bridge_dir_for_bridge_id,
            confirm_dialog_if_open,
            inject_slash_command,
            model_switch_acknowledged,
            read_claude_status_model,
            read_model_env,
            read_model_picker_values,
            wait_for_input_ready,
        )
        from omnigent.harnesses.claude_native.main import (
            resolve_claude_native_model_selection,
            stored_claude_catalog_rows,
            stored_claude_picker_values,
        )
        from omnigent.inference_config import (
            binding_for_harness,
            load_runtime_inference_config,
            resolve_bound_model,
        )
        from omnigent.models.claude_model_vocabulary import (
            alias_pins,
            canonical_claude_id,
            claude_model_alias,
            claude_model_command_arg,
            matches_claude_model,
            normalized_model_id,
            picker_command_values,
        )

        if model is None or not model.strip():
            return Response(status_code=204)
        # The server rolls the pick back after its forward timeout, so no key may
        # reach the terminal past this deadline.
        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        selected_model = model.strip()
        claude_config = await _resolve_session_claude_launch_config(conv_id)
        resolved_model = (
            resolve_claude_native_model_selection(selected_model, claude_config) or selected_model
        )
        # Translate through the pane's picker values, aliases, and custom slot.
        # An unknown spelling must fail before any command reaches the terminal.
        env = read_model_env(bridge_dir) or None
        cached_options = _claude_model_options_rows.get(conv_id)
        if cached_options is not None:
            picker_values = picker_command_values(cached_options[1])
        else:
            stored_rows = stored_claude_catalog_rows(claude_config)
            if stored_rows is not None and not stored_rows:
                # Discovery stored an authoritative empty catalog (every
                # picker entry disabled): launch-recorded bridge values are
                # stale vocabulary, so nothing is switchable.
                picker_values: list[str] = []
            else:
                picker_values = read_model_picker_values(bridge_dir)
                if not picker_values:
                    picker_values = stored_claude_picker_values(claude_config, stored_rows)
        model_arg = claude_model_command_arg(resolved_model, env, picker_values=picker_values)
        inference_config = load_runtime_inference_config()
        bound_model = binding_for_harness(inference_config, "claude-native") is not None
        if bound_model:
            resolved_model = resolve_bound_model(inference_config, "claude-native", selected_model)
            model_arg = resolved_model
        if model_arg is None:
            _logger.warning(
                "claude-native model change: %r has no spelling session=%s accepts "
                "(pins=%s, picker=%s)",
                resolved_model,
                conv_id,
                sorted(env or ()),
                picker_values,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_model_unsupported",
                    "detail": (
                        f"This Claude terminal cannot switch to {resolved_model}: "
                        "its /model picker has no spelling for that model."
                    ),
                },
            )
        command = f"/model {model_arg}"

        def _model_failed(exc: BaseException) -> JSONResponse:
            # Always log the full cause; the reply carries it only when actionable.
            safe_detail = _client_safe_error_detail(exc, context="claude-native model change")
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_model_failed",
                    "detail": _claude_pane_blocked_detail(exc, retry="switch models again")
                    or safe_detail,
                    **({"waiting_on_person": True} if _claude_waits_on_person(exc) else {}),
                },
            )

        # A session woken for this change may still be booting its TUI, which drops
        # typed keys. Wait for the prompt first, so the baseline below is the booted
        # pane's model rather than an empty or leftover snapshot.
        prompt_budget_s = min(_CLAUDE_CONTROL_PROMPT_WAIT_S, deadline.remaining_s())
        wait_started = time.monotonic()
        wait_error: Exception | None = None
        try:
            await _drive_claude_pane(
                deadline,
                wait_for_input_ready,
                bridge_dir,
                ready_timeout_s=prompt_budget_s,
                timeout_s=1.0,
            )
        except (RuntimeError, OSError) as exc:
            wait_error = exc
        waited_s = time.monotonic() - wait_started
        _logger.info(
            "claude-native model change for session=%s waited %.1fs for the Claude prompt: %s",
            conv_id,
            waited_s,
            "ready" if wait_error is None else type(wait_error).__name__,
            extra=debug_event(
                "claude_native_model_change_prompt_wait",
                session_id=conv_id,
                waited_ms=round(waited_s * 1000),
                budget_ms=round(prompt_budget_s * 1000),
                timed_out=isinstance(wait_error, ClaudePromptTimeout),
                error_type=None if wait_error is None else type(wait_error).__name__,
            ),
        )
        if wait_error is not None:
            return _model_failed(wait_error)
        baseline = await asyncio.to_thread(read_claude_status_model, bridge_dir)
        # Verify against the statusLine snapshot the forwarder already polls:
        # Claude rewrites it on every render, including right after ``/model``.
        # Expected spellings come from this session's own catalog rows (every
        # row's ``model`` is the harness's own resolution), plus the typed arg
        # and its selection mapping. Success replies only after the pane
        # actually switched; the swallowed-dialog case answers non-2xx so the
        # server surfaces it instead of the row silently claiming the pick.
        expected = {value for value in (resolved_model, model_arg) if value}
        cached_rows = _claude_model_options_rows.get(conv_id)
        for row in cached_rows[1] if cached_rows is not None else []:
            if row.get("id") in (selected_model, resolved_model) or row.get("model") in (
                selected_model,
                resolved_model,
            ):
                row_model = row.get("model")
                if isinstance(row_model, str) and row_model:
                    expected.add(row_model)
        # Claude Code's statusLine names a 1M model without its ``[1m]`` marker,
        # so once the marker reached the pane, the unmarked name confirms it.
        unmarked_expected: set[str] = set()
        long_context_requested = marker_sent = False
        if not bound_model:
            # A repeated alias pick keeps the same model; its launch pin proves
            # the exact generation even when the options cache is cold.
            long_context_requested = any(
                value.lower().endswith("[1m]")
                for value in (selected_model, resolved_model or "", model_arg)
            )
            pinned = alias_pins(env or {}).get(model_arg.lower().removesuffix("[1m]"))
            # A translation that dropped the marker leaves the pane on the plain
            # model, which must not confirm a 1M pick.
            marker_sent = any(
                value.lower().endswith("[1m]") for value in (model_arg, pinned or "")
            )
            if pinned:
                if long_context_requested and not pinned.lower().endswith("[1m]"):
                    pinned += "[1m]"
                expected.add(pinned)
            if long_context_requested:
                expected = {value for value in expected if value.lower().endswith("[1m]")}
            if marker_sent:
                unmarked_expected = {normalized_model_id(value) for value in expected}
            expected.update(
                canonical for value in tuple(expected) if (canonical := canonical_claude_id(value))
            )
        elif model_arg.lower().endswith("[1m]"):
            # A bound 1M pick is typed with its marker too, and the statusLine
            # names the model without it; the unmarked name confirms the pick.
            unmarked_expected = {normalized_model_id(value) for value in expected}

        if not bound_model:
            aliases = {
                alias
                for alias, pinned in alias_pins(env or {}).items()
                if matches_claude_model(pinned, expected, unmarked_expected)
            }
            if resolved_model and (alias := claude_model_alias(resolved_model, env or {})):
                aliases.add(normalized_model_id(alias))
            for alias in aliases:
                expected.add(alias + ("[1m]" if long_context_requested else ""))
                if marker_sent:
                    unmarked_expected.add(alias)

        def _switched(current: str | None) -> bool:
            return matches_claude_model(
                current, expected, unmarked_expected, bound_model=bound_model
            ) or bool(current and baseline and current != baseline)

        watch = await _keep_saved_default(
            conv_id,
            model_arg,
            "model",
            expected_models=expected,
            unmarked_models=unmarked_expected,
            bound_model=bound_model,
        )
        submit_started = threading.Event()
        try:
            await _drive_claude_pane(
                deadline,
                inject_slash_command,
                bridge_dir,
                command=command,
                timeout_s=1.0,
                # A boot that used the prompt budget still leaves the injection a
                # short wait for a torn capture right after the prompt rendered.
                ready_timeout_s=min(deadline.remaining_s(), max(1.0, prompt_budget_s - waited_s)),
                auto_confirm=True,
                confirm_hint=SWITCH_MODEL_DIALOG_HINT,
                submit_started=submit_started,
            )
        except asyncio.CancelledError:
            if not submit_started.is_set():
                await _stop_saved_default(watch)
            raise
        except ClaudeInjectionCancelled as exc:
            # The budget can lapse in the dialog watch after ``/model`` was submitted;
            # a pane that already switched must not be rolled back. Read only, no keys.
            if _switched(await asyncio.to_thread(read_claude_status_model, bridge_dir)):
                return Response(status_code=204)
            if not submit_started.is_set():
                await _stop_saved_default(watch)
            return _model_failed(exc)
        except (RuntimeError, ValueError, OSError) as exc:
            if not submit_started.is_set():
                await _stop_saved_default(watch)
            return _model_failed(exc)
        # The prompt wait comes out of this window, keeping the whole request
        # inside the server's forward timeout.
        confirm_window_s = min(_CLAUDE_MODEL_CONFIRM_TIMEOUT_S, deadline.remaining_s())
        confirm_deadline = time.monotonic() + confirm_window_s
        # A switch typed into a busy pane is queued; its turn may settle before the deadline.
        was_busy = _native_pane_status.get(conv_id) in ("running", "waiting")
        while True:
            current = await asyncio.to_thread(read_claude_status_model, bridge_dir)
            if _switched(current):
                # The pane switched. When it landed somewhere other than the
                # expected spelling, the forwarder's verbatim report is the
                # truth the UI will settle on — the command still took effect.
                return Response(status_code=204)
            if await asyncio.to_thread(model_switch_acknowledged, bridge_dir, command=command):
                # Claude Code acknowledged the command on the pane while the
                # statusLine snapshot still reads otherwise; the forwarder's
                # report settles the row on what the pane actually runs.
                _logger.info(
                    "claude-native model change for session=%s confirmed by Claude Code's "
                    "acknowledgement; statusLine still reports %r",
                    conv_id,
                    current,
                    extra={"session_id": conv_id},
                )
                return Response(status_code=204)
            if baseline is None and current is None:
                # No statusLine snapshot on either side of the injection: a
                # live wrapper-managed pane writes one on every render, so
                # this is a shape without the wrapper — the switch is
                # unverifiable, not failed. Report success and leave the
                # forwarder to reconcile the row.
                _logger.warning(
                    "claude-native model change for session=%s could not be verified: "
                    "no statusLine snapshot",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return Response(status_code=204)
            # The dialog can render after the injection's short watch; answer it
            # inside the window. A lapsed budget ends the window like a timeout.
            if deadline.is_set():
                break
            await _drive_claude_pane(
                deadline, confirm_dialog_if_open, bridge_dir, hint=SWITCH_MODEL_DIALOG_HINT
            )
            if _native_pane_status.get(conv_id) in ("running", "waiting"):
                was_busy = True
            if time.monotonic() >= confirm_deadline:
                break
            await asyncio.sleep(_CLAUDE_MODEL_CONFIRM_POLL_S)
        if was_busy:
            # Mid-turn switch: Claude queues the typed command and applies it
            # when the turn settles — its confirm dialog can pop minutes from
            # now. Not a failure: answer success, keep a detached watcher on
            # the late dialog, and let the forwarder's report settle the
            # picker when the switch actually lands.
            watcher = asyncio.create_task(
                _watch_late_model_dialog(conv_id, bridge_dir, expected),
                name=f"claude-model-dialog-{conv_id}",
            )
            _model_dialog_watchers.add(watcher)
            watcher.add_done_callback(_model_dialog_watchers.discard)
            _logger.info(
                "claude-native model change for session=%s is queued behind an active "
                "turn; watching for the late confirm dialog",
                conv_id,
                extra={"session_id": conv_id},
            )
            return Response(status_code=204)
        return JSONResponse(
            status_code=503,
            content={
                "error": "claude_native_model_unconfirmed",
                "detail": (
                    f"the terminal did not confirm the switch to {model_arg} within "
                    f"{confirm_window_s:.0f}s — a dialog may be open in the pane"
                ),
            },
        )

    async def _handle_cursor_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.cursor_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )

        if model is None or not model.strip():
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        selected_model = model.strip()
        expected_display_name = _session_cursor_model_names.get(conv_id, {}).get(selected_model)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=selected_model,
                expected_display_name=expected_display_name,
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "cursor_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="cursor-native model change"),
                },
            )
        return Response(status_code=204)

    async def _handle_kiro_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.kiro_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )

        if model is None or not model.strip():
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=model.strip(),
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "kiro_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="kiro-native model change"),
                },
            )
        return Response(status_code=204)

    async def _handle_devin_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )
        from omnigent.harnesses.devin_native.main import resolve_devin_launch_model

        if model is None or not model.strip():
            return Response(status_code=204)
        # Devin has no separate effort flag — effort is a suffix on the model id.
        # Compose the picked family with the session's remembered effort so a
        # New-Chat (model, effort) pick lands on the same variant the launch path
        # composes (compose is idempotent for an already-composed id).
        composed = await asyncio.to_thread(
            resolve_devin_launch_model,
            model.strip(),
            _session_reasoning_effort.get(conv_id),
        )
        if not composed:
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=composed,
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="devin-native model change"),
                },
            )
        return Response(status_code=204)

    async def _handle_devin_native_permission_mode_change(
        conv_id: str,
        mode: str | None,
    ) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_permission_mode,
        )

        if mode is None or not mode.strip():
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            settled = await asyncio.to_thread(
                inject_permission_mode,
                bridge_dir,
                mode=mode.strip(),
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_permission_mode_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="devin-native permission mode change"
                    ),
                },
            )
        return JSONResponse(status_code=200, content={"permission_mode": settled})

    async def _handle_devin_native_effort_change(
        conv_id: str,
        effort: str | None,
    ) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )
        from omnigent.harnesses.devin_native.main import resolve_devin_launch_model

        # Devin has no `/effort`: effort is a suffix on the model id, so an effort
        # switch is a `/model <family+effort>` re-inject. Re-compose the session's
        # pinned model with the new effort. With no pinned model there is nothing
        # to re-inject now — the executor still composes it on the next turn.
        model = await _fetch_session_model_override(conv_id)
        if not model or not model.strip():
            return Response(status_code=204)
        composed = await asyncio.to_thread(resolve_devin_launch_model, model.strip(), effort)
        if not composed:
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=composed,
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_effort_failed",
                    "detail": _client_safe_error_detail(exc, context="devin-native effort change"),
                },
            )
        return Response(status_code=204)

    async def _handle_devin_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_slash_command,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_slash_command,
                bridge_dir,
                command="/compact",
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="devin-native compact"),
                },
            )
        return Response(status_code=200)

    async def _inject_claude_native_slash(conv_id: str, *, command: str, action: str) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            inject_slash_command,
        )

        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        try:
            await _drive_claude_pane(
                deadline,
                inject_slash_command,
                bridge_dir,
                command=command,
                timeout_s=1.0,
                ready_timeout_s=min(_CLAUDE_CONTROL_PROMPT_WAIT_S, deadline.remaining_s()),
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"claude_native_{action}_failed",
                    "detail": _client_safe_error_detail(exc, context=f"claude-native {action}"),
                },
            )
        return Response(status_code=200)

    async def _handle_claude_native_compact(conv_id: str) -> Response:
        return await _inject_claude_native_slash(conv_id, command="/compact", action="compact")

    async def _handle_claude_native_clear(conv_id: str) -> Response:
        return await _inject_claude_native_slash(conv_id, command="/clear", action="clear")

    async def _inject_codex_native_slash(conv_id: str, *, command: str, action: str) -> Response:
        registry = resource_registry.terminal_registry
        instance = registry.get(conv_id, "codex", "main") if registry is not None else None
        if instance is None or not instance.running:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"codex_native_{action}_failed",
                    "detail": "Codex terminal is not running; reconnect first.",
                },
            )

        socket_path = str(instance.socket_path)
        target = instance.tmux_target

        try:
            await asyncio.to_thread(_inject_codex_slash_command, socket_path, target, command)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"codex_native_{action}_failed",
                    "detail": _client_safe_error_detail(exc, context=f"codex-native {action}"),
                },
            )
        return Response(status_code=200)

    async def _handle_codex_native_compact(conv_id: str) -> Response:
        return await _inject_codex_native_slash(conv_id, command="/compact", action="compact")

    async def _handle_codex_native_clear(conv_id: str) -> Response:
        return await _inject_codex_native_slash(conv_id, command="/clear", action="clear")

    async def _handle_opencode_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
        )
        from omnigent.harnesses.opencode_native.client import OpenCodeClientError

        server = _AUTO_OPENCODE_SERVERS.get(conv_id)
        state = read_bridge_state(bridge_dir_for_bridge_id(conv_id))
        if server is None or state is None or not state.opencode_session_id:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_compact_failed",
                    "detail": "OpenCode session is not active; reconnect first.",
                },
            )
        client = server.client()
        try:
            await client.compact(state.opencode_session_id)
        except (httpx.HTTPError, OpenCodeClientError, RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="opencode-native compact"),
                },
            )
        finally:
            await client.aclose()
        return Response(status_code=200)

    async def _opencode_native_model_options(conv_id: str) -> list[_JsonObject]:
        from omnigent.harnesses.opencode_native import app_server as opencode_app_server
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
        )

        state = read_bridge_state(bridge_dir_for_bridge_id(conv_id))
        if state is None or not state.server_base_url:
            raise _CodexNativeModelOptionsNotReady("OpenCode-native app-server is not ready yet.")
        server_pid = getattr(state, "server_pid", None)
        client = (
            opencode_app_server.client_for_state(
                base_url=state.server_base_url,
                auth_secret=state.auth_secret,
                directory=state.workspace,
                server_pid=server_pid,
                server_start_id=getattr(state, "server_start_id", None),
            )
            if server_pid is not None
            else opencode_app_server.client_for_state(
                base_url=state.server_base_url,
                auth_secret=state.auth_secret,
                directory=state.workspace,
            )
        )
        try:
            models = await client.list_models()
        finally:
            await client.aclose()
        return _opencode_model_options_from_catalog(models)

    async def _handle_opencode_native_model_change(conv_id: str, model: str | None) -> Response:
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
            update_last_applied_model,
            update_model_override,
        )
        from omnigent.harnesses.opencode_native.client import OpenCodeClientError
        from omnigent.inference_config import (
            binding_for_harness,
            load_runtime_inference_config,
            resolve_bound_model,
        )

        inference_config = load_runtime_inference_config()
        if binding_for_harness(inference_config, "opencode-native") is not None:
            selected = resolve_bound_model(inference_config, "opencode-native", model)
            model = f"omnigent/{selected}" if selected is not None else None
        bridge_dir = bridge_dir_for_bridge_id(conv_id)
        updated = await asyncio.to_thread(update_model_override, bridge_dir, model)
        model_ref = _opencode_model_ref(model)
        server = _AUTO_OPENCODE_SERVERS.get(conv_id)
        state = (
            await asyncio.to_thread(read_bridge_state, bridge_dir) if server is not None else None
        )
        if model_ref is not None and server is not None and state is not None:
            # The TUI and the next turn pick the model up from the session.
            client = server.client()
            try:
                await client.set_model(
                    state.opencode_session_id,
                    provider_id=model_ref["providerID"],
                    model_id=model_ref["id"],
                    variant=model_ref.get("variant"),
                )
            except (httpx.HTTPError, OpenCodeClientError):
                _logger.warning(
                    "OpenCode set_model failed for %s; the next prompt retries it",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
            else:
                await asyncio.to_thread(update_last_applied_model, bridge_dir, model)
            finally:
                await client.aclose()
        return Response(status_code=200 if updated else 204)

    async def _handle_opencode_native_clear(conv_id: str) -> Response:
        if _session_harness_name(conv_id) != "opencode-native":
            return Response(status_code=204)
        if server_client is not None:
            with contextlib.suppress(httpx.HTTPError):
                await server_client.patch(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                    json={"external_session_id": None},
                    params={"include_usage": "false"},
                    timeout=10.0,
                )
        try:
            spec = await _resolve_session_agent_spec(conv_id)
        except OmnigentError:
            spec = None
        try:
            # The idle pane reaper holds this lock while it releases the relay this reuses.
            async with _opencode_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock()):
                await _auto_create_opencode_terminal(
                    conv_id,
                    resource_registry,
                    _publish_event,
                    agent_spec=spec,
                    server_client=server_client,
                    ensure_comment_relay=_ensure_comment_relay_started,
                    fresh=True,
                )
        except Exception as exc:  # noqa: BLE001 - report relaunch failure to caller.
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_clear_failed",
                    "detail": _client_safe_error_detail(exc, context="opencode-native clear"),
                },
            )
        return Response(status_code=200)

    async def _handle_cursor_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.cursor_native.bridge import (
            bridge_dir_for_session_id,
            inject_user_message,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        _publish_event(conv_id, {"type": "response.compaction.in_progress", "task_id": conv_id})
        try:
            await asyncio.to_thread(
                inject_user_message,
                bridge_dir,
                content="/summarize",
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
            return JSONResponse(
                status_code=503,
                content={
                    "error": "cursor_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="cursor-native compact"),
                },
            )
        return Response(status_code=200)

    async def _handle_pi_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.pi_native.bridge import bridge_dir_for_session_id, enqueue_compact

        try:
            await asyncio.to_thread(
                enqueue_compact,
                bridge_dir_for_session_id(conv_id),
            )
        except OSError as exc:
            _logger.warning(
                "Pi-native compact failed for session=%s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "pi_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="pi-native compact"),
                },
            )
        return Response(status_code=200)

    def _inject_codex_slash_command(socket_path: str, target: str, command: str) -> None:
        # Typing a slash command opens Codex's slash-command popup, which draws
        # asynchronously: an Enter sent back-to-back is swallowed by the
        # still-opening popup and the command never submits, so settle first.
        from omnigent.harnesses.claude_native.bridge import _run_tmux

        _run_tmux(socket_path, "send-keys", "-t", target, "C-u")
        _run_tmux(socket_path, "send-keys", "-l", "-t", target, command)
        time.sleep(_CODEX_POPUP_RENDER_S)
        _run_tmux(socket_path, "send-keys", "-t", target, "Enter")

    def _inject_codex_permission_mode(
        socket_path: str,
        target: str,
        *,
        label: str,
        needs_confirm: bool,
    ) -> bool:
        # Drive Codex's /permissions popup: open it, read its rows to find the
        # digit that selects *label*, then press it. Which rows the popup lists
        # depends on the session's codex config (Read Only shows only with a
        # read-only permission profile) and their order can vary, so the digit is
        # read from the live popup. If the popup can't be read in time (a busy
        # TUI, a slow draw), fall back to the preset's conventional menu position
        # rather than failing the switch. Full Access opens a "Yes, continue
        # anyway" sub-dialog whose first option (digit 1) confirms. A settle pause
        # between keystrokes is required — each screen draws asynchronously, and
        # typing the command then pressing Enter back-to-back races the slash-menu
        # so the command never submits.
        #
        # Returns True once a digit is pressed for *label* (from the live popup,
        # or its conventional position on fallback); False when the popup was read
        # but lists no row for *label*.
        from omnigent.codex_approval_modes import (
            CODEX_NATIVE_PERMISSION_PRESETS,
            codex_permissions_menu,
        )
        from omnigent.harnesses.claude_native.bridge import _capture_pane, _run_tmux

        # Reset to a clean composer so the command submits: close any stray
        # menu/popup, then clear the line. C-u also wipes any text the TUI user
        # was mid-typing — a rare, accepted cost for reliable injection.
        _run_tmux(socket_path, "send-keys", "-t", target, "Escape")
        _run_tmux(socket_path, "send-keys", "-t", target, "C-u")
        _run_tmux(socket_path, "send-keys", "-l", "-t", target, "/permissions")
        time.sleep(_CODEX_POPUP_RENDER_S)
        _run_tmux(socket_path, "send-keys", "-t", target, "Enter")

        # Wait for the popup to draw. Anchor on seeing at least two known preset
        # rows (every popup variant lists Ask for approval and Full Access)
        # rather than any numbered line, so a numbered list still visible in the
        # transcript above can't be mistaken for the rendered popup.
        known_labels = {preset.label for preset in CODEX_NATIVE_PERMISSION_PRESETS}

        def _read_menu() -> dict[str, str]:
            return codex_permissions_menu(_capture_pane(socket_path, target))

        deadline = time.monotonic() + _CODEX_PERMISSION_MENU_BUDGET_S
        options: dict[str, str] = {}
        while True:
            time.sleep(_CODEX_POPUP_RENDER_S)
            options = _read_menu()
            if len(options.keys() & known_labels) >= 2:
                break
            if time.monotonic() >= deadline:
                options = {}
                break

        if options:
            # The live popup was read: trust it. A missing row means this
            # session's codex genuinely doesn't offer the preset (e.g. Read Only
            # without a read-only permission profile). Re-read once to tolerate a
            # partially-drawn popup before concluding the row is absent.
            digit = options.get(label)
            if digit is None:
                time.sleep(_CODEX_POPUP_RENDER_S)
                digit = _read_menu().get(label)
            if digit is None:
                # Close the popup so the TUI isn't stranded in it.
                _run_tmux(socket_path, "send-keys", "-t", target, "Escape")
                return False
        else:
            # The popup couldn't be read within the budget (a busy or slow TUI).
            # Fall back to the preset's conventional menu position and let the
            # confirmation echo gate correctness, rather than failing the switch.
            digit = next(
                (
                    str(position)
                    for position, preset in enumerate(CODEX_NATIVE_PERMISSION_PRESETS, start=1)
                    if preset.label == label
                ),
                None,
            )
            if digit is None:
                return False
        _run_tmux(socket_path, "send-keys", "-l", "-t", target, digit)
        if needs_confirm:
            time.sleep(_CODEX_POPUP_RENDER_S)
            _run_tmux(socket_path, "send-keys", "-l", "-t", target, "1")
        return True

    def _codex_permission_mode_confirmed(socket_path: str, target: str, label: str) -> bool:
        from omnigent.codex_approval_modes import codex_permission_switch_confirmed
        from omnigent.harnesses.claude_native.bridge import _capture_pane

        deadline = time.monotonic() + _CODEX_PERMISSION_CONFIRM_BUDGET_S
        while True:
            if codex_permission_switch_confirmed(_capture_pane(socket_path, target), label):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_CODEX_POPUP_RENDER_S)

    async def _handle_hermes_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.hermes_native.bridge import (
            bridge_dir_for_session_id,
            inject_compress_command,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(inject_compress_command, bridge_dir, timeout_s=1.0)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "hermes_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="hermes-native compact"),
                },
            )
        return Response(status_code=200)

    async def _handle_qwen_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.qwen_native.bridge import (
            bridge_dir_for_session_id,
            submit_user_message,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        _publish_event(conv_id, {"type": "response.compaction.in_progress", "task_id": conv_id})
        try:
            await asyncio.to_thread(submit_user_message, bridge_dir, content="/compress")
        except (RuntimeError, OSError) as exc:
            _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
            return JSONResponse(
                status_code=503,
                content={
                    "error": "qwen_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="qwen-native compact"),
                },
            )
        return Response(status_code=200)

    def _is_sdk_compact_body(body: dict[str, Any]) -> bool:
        """Return whether a buffered body is the synthesized claude-sdk ``/compact``.

        The compact control is dispatched as a resumed turn whose sole content is
        the literal ``/compact`` slash command. The continuation drain uses this
        to dispatch a buffered ``/compact`` as its OWN turn (never coalesced
        behind a later message), so the SDK still sees it as the turn prompt and
        runs native compaction.
        """
        content = body.get("content")
        if not isinstance(content, list) or len(content) != 1:
            return False
        part = content[0]
        return (
            isinstance(part, dict)
            and part.get("type") == "input_text"
            and part.get("text") == "/compact"
        )

    async def _handle_claude_sdk_compact(conv_id: str) -> Response:
        """Compact a claude-sdk session by sending it the ``/compact`` command.

        The Claude SDK owns its own context window in the harness subprocess,
        so Omnigent-side transcript compaction is ineffective for it. The
        effective path is to send the literal ``/compact`` slash command to
        the live client, which runs native compaction — the same PreCompact
        path auto-compaction uses, whose ``response.compaction.completed`` the
        executor already emits. We do that by dispatching a resumed
        ``/compact`` turn: buffered behind an in-flight turn (the harness has a
        single client), started immediately otherwise. Returns 200 so the
        Omnigent server treats the control as handled and skips its own
        (transcript-only) compaction.
        """
        compact_body: _JsonObject = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "/compact"}],
            "conversation_id": conv_id,
        }
        # Serialize the active-turn check + slot bind through the same ingest
        # gate the message path uses. Without it, the idle branch's check and
        # its `_active_turns` bind straddle an `await` (history load), so a
        # message arriving in that window also sees the session idle and binds
        # the slot — the two turns then clobber each other's `_active_turns`
        # entry and race the single live SDK client. Under the gate one reaches
        # its bind before the other's check, so the loser buffers instead.
        _seq = _ingest_next_seq.get(conv_id, 0)
        _ingest_next_seq[conv_id] = _seq + 1
        _cond = _ingest_cond.get(conv_id)
        if _cond is None:
            _cond = asyncio.Condition()
            _ingest_cond[conv_id] = _cond
        async with _cond:
            while _ingest_now_serving.get(conv_id, 0) != _seq:
                await _cond.wait()
        try:
            # A turn is already running: buffer so /compact runs as the next turn
            # rather than racing the live one; the buffer drains via
            # _check_and_start_next_turn once the active turn ends. The buffered
            # compact's own in_progress comes from the executor when it later runs
            # — publishing an up-front spinner here would show "Compacting…" while
            # the prior turn is still working, so only the idle path does that.
            if conv_id in _active_turns:
                _session_message_buffers.setdefault(conv_id, []).append(compact_body)
                return Response(status_code=200)

            # Publish the compaction spinner up front so the UI shows "Compacting
            # conversation…" immediately, like the native handlers — the executor's
            # own in_progress fires only once the SDK PreCompact hook hits (mid-turn),
            # by which point the generic running status has shown "Working…". The
            # relay swallows the executor's later duplicate; `completed` (or the
            # turn-end `failed` fallback in _on_proxy_stream_end) clears the spinner.
            _publish_event(
                conv_id, {"type": "response.compaction.in_progress", "task_id": conv_id}
            )
            _sdk_compact_inprogress.add(conv_id)
            try:
                new_item: _JsonObject = {
                    "type": "message",
                    "role": "user",
                    "content": compact_body["content"],
                }
                if conv_id in _session_histories:
                    _session_histories[conv_id].append(new_item)
                else:
                    loaded = await _load_history_as_input(conv_id)
                    loaded.append(new_item)
                    _session_histories[conv_id] = loaded

                _begin_turn_slot(conv_id)
                _publish_turn_status(conv_id, "running")
                _turn_task = asyncio.create_task(
                    _run_turn_bg(compact_body, conv_id),
                    name=f"compact-{conv_id}",
                )
                _active_turns[conv_id] = _turn_task
                _turn_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(_turn_task)
            except Exception:
                # Never strand the spinner if the turn fails to start.
                _sdk_compact_inprogress.discard(conv_id)
                _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
                raise
            return Response(status_code=200)
        finally:
            async with _cond:
                _ingest_now_serving[conv_id] = _seq + 1
                _cond.notify_all()

    def _retire_ingest_ticket(conv_id: str, seq: int, cond: asyncio.Condition) -> None:
        """Advance the ingest gate past an abandoned ticket once its turn comes."""

        async def retire() -> None:
            async with cond:
                while _ingest_now_serving.get(conv_id, 0) < seq:
                    if _ingest_cond.get(conv_id) is not cond:
                        return  # The session's gate was torn down meanwhile.
                    await cond.wait()
                if _ingest_now_serving.get(conv_id, 0) == seq:
                    _ingest_now_serving[conv_id] = seq + 1
                    cond.notify_all()

        task = asyncio.create_task(retire(), name=f"retire-ingest-{conv_id}")
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    async def _handle_claude_sdk_clear(conv_id: str) -> Response:
        """Drop a claude-sdk session's live client and history before ``/clear``.

        Called only for a ``clear`` marked ``continue_in_new_session``: the
        server then continues the work in a fresh session, so this one ends
        here; a later message rebuilds its client from the transcript.
        Refused with 409 while a turn runs or messages wait for one, through
        the same ingest gate the message path uses.
        """
        _seq = _ingest_next_seq.get(conv_id, 0)
        _ingest_next_seq[conv_id] = _seq + 1
        _cond = _ingest_cond.setdefault(conv_id, asyncio.Condition())
        try:
            async with _cond:
                while _ingest_now_serving.get(conv_id, 0) != _seq:
                    if _ingest_cond.get(conv_id) is not _cond:
                        # The session was deleted while this waited: its gate
                        # is gone, so answer without recreating it.
                        return JSONResponse(
                            status_code=410,
                            content={
                                "error": "claude_sdk_clear_session_gone",
                                "detail": "The session was deleted.",
                            },
                        )
                    await _cond.wait()
        except asyncio.CancelledError:
            # Give up the place in line without jumping the input ahead of it,
            # or later input for the session would wait on it forever.
            _retire_ingest_ticket(conv_id, _seq, _cond)
            raise
        try:
            if conv_id in _active_turns or _session_message_buffers.get(conv_id):
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "claude_sdk_clear_busy",
                        "detail": "A turn is running; stop it before /clear.",
                    },
                )
            _session_histories.pop(conv_id, None)
            await _release_session_harness(conv_id)
            return Response(status_code=200)
        finally:
            async with _cond:
                _ingest_now_serving[conv_id] = _seq + 1
                _cond.notify_all()

    async def _handle_claude_native_cost_popup(
        conv_id: str,
        elicitation_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            display_cost_approval_popup,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        config_file = await _native_cost_popup_config_file(conv_id, "claude-native")
        try:
            await asyncio.to_thread(
                display_cost_approval_popup,
                bridge_dir,
                session_id=conv_id,
                elicitation_id=elicitation_id,
                message=message,
                policy_name=policy_name,
                timeout_s=1.0,
                config_file=config_file,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_cost_popup_failed",
                    "detail": _client_safe_error_detail(exc, context="claude-native cost popup"),
                },
            )
        return Response(status_code=204)

    async def _handle_codex_native_cost_popup(
        conv_id: str,
        elicitation_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.native.native_cost_popup import launch_cost_popup

        registry = resource_registry.terminal_registry
        instance = registry.get(conv_id, "codex", "main") if registry is not None else None
        if instance is None or not instance.running:
            return Response(status_code=204)
        config_file = await _native_cost_popup_config_file(conv_id, "codex-native")
        try:
            await asyncio.to_thread(
                launch_cost_popup,
                str(instance.socket_path),
                instance.tmux_target,
                config_file,
                session_id=conv_id,
                elicitation_id=elicitation_id,
                message=message,
                policy_name=policy_name,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_cost_popup_failed",
                    "detail": _client_safe_error_detail(exc, context="codex-native cost popup"),
                },
            )
        return Response(status_code=204)

    async def _handle_opencode_native_cost_popup(
        conv_id: str,
        elicitation_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.native.native_cost_popup import launch_cost_popup

        registry = resource_registry.terminal_registry
        instance = registry.get(conv_id, "opencode", "main") if registry is not None else None
        if instance is None or not instance.running:
            return Response(status_code=204)
        config_file = await _native_cost_popup_config_file(conv_id, "opencode-native")
        try:
            await asyncio.to_thread(
                launch_cost_popup,
                str(instance.socket_path),
                instance.tmux_target,
                config_file,
                session_id=conv_id,
                elicitation_id=elicitation_id,
                message=message,
                policy_name=policy_name,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_cost_popup_failed",
                    "detail": _client_safe_error_detail(exc, context="opencode-native cost popup"),
                },
            )
        return Response(status_code=204)

    async def _handle_opencode_native_blocked_notice(
        conv_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.native.native_cost_popup import launch_blocked_notice

        registry = resource_registry.terminal_registry
        instance = registry.get(conv_id, "opencode", "main") if registry is not None else None
        if instance is None or not instance.running:
            return Response(status_code=204)
        try:
            await asyncio.to_thread(
                launch_blocked_notice,
                str(instance.socket_path),
                instance.tmux_target,
                message=message,
                policy_name=policy_name,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_blocked_notice_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="opencode-native blocked notice"
                    ),
                },
            )
        return Response(status_code=204)

    return NativeControls(
        codex_native_model_options=_codex_native_model_options,
        handle_claude_native_btw_dismiss=_handle_claude_native_btw_dismiss,
        handle_claude_native_clear=_handle_claude_native_clear,
        handle_claude_native_compact=_handle_claude_native_compact,
        handle_claude_native_cost_popup=_handle_claude_native_cost_popup,
        handle_claude_native_effort_change=_handle_claude_native_effort_change,
        handle_claude_native_model_change=_handle_claude_native_model_change,
        handle_claude_native_permission_mode_change=_handle_claude_native_permission_mode_change,
        handle_claude_native_run_in_background=_handle_claude_native_run_in_background,
        handle_claude_sdk_clear=_handle_claude_sdk_clear,
        handle_claude_sdk_compact=_handle_claude_sdk_compact,
        handle_codex_native_approval_mode_change=_handle_codex_native_approval_mode_change,
        handle_codex_native_clear=_handle_codex_native_clear,
        handle_codex_native_compact=_handle_codex_native_compact,
        handle_codex_native_cost_popup=_handle_codex_native_cost_popup,
        handle_codex_native_plan_mode_change=_handle_codex_native_plan_mode_change,
        handle_codex_native_settings_update=_handle_codex_native_settings_update,
        handle_cursor_native_compact=_handle_cursor_native_compact,
        handle_cursor_native_model_change=_handle_cursor_native_model_change,
        handle_devin_native_compact=_handle_devin_native_compact,
        handle_devin_native_effort_change=_handle_devin_native_effort_change,
        handle_devin_native_model_change=_handle_devin_native_model_change,
        handle_devin_native_permission_mode_change=_handle_devin_native_permission_mode_change,
        handle_hermes_native_compact=_handle_hermes_native_compact,
        handle_kiro_native_model_change=_handle_kiro_native_model_change,
        handle_opencode_native_blocked_notice=_handle_opencode_native_blocked_notice,
        handle_opencode_native_clear=_handle_opencode_native_clear,
        handle_opencode_native_compact=_handle_opencode_native_compact,
        handle_opencode_native_cost_popup=_handle_opencode_native_cost_popup,
        handle_opencode_native_model_change=_handle_opencode_native_model_change,
        handle_pi_native_compact=_handle_pi_native_compact,
        handle_pi_native_effort_change=_handle_pi_native_effort_change,
        handle_pi_native_model_change=_handle_pi_native_model_change,
        handle_qwen_native_compact=_handle_qwen_native_compact,
        is_sdk_compact_body=_is_sdk_compact_body,
        opencode_native_model_options=_opencode_native_model_options,
        teardown_session_terminals=_teardown_session_terminals,
    )
