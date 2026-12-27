"""Executor that bridges Omnigent messages into a native Codex TUI thread."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

from websockets.exceptions import WebSocketException

from omnigent.debug_logging import debug_event
from omnigent.errors import OmnigentError
from omnigent.harnesses.codex_native import side_chat
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
    CodexMessage,
    CodexParams,
    client_for_transport,
    codex_resume_required_model_provider,
    codex_resume_unconfigured_model_provider,
    input_too_large_limits,
    is_compaction_steer_refusal,
    is_project_hooks_config_refusal,
    is_server_draining_error,
    is_stale_active_turn_error,
    read_turn_user_message_client_ids,
    resolve_codex_effort_for_model,
)
from omnigent.harnesses.codex_native.bridge import (
    CODEX_APP_SERVER_STOPPED,
    CODEX_NATIVE_BRIDGE_DIR_ENV_VAR,
    CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
    CODEX_NATIVE_STARTUP_PUBLICATION_GRACE_SECONDS,
    CODEX_STARTUP_PENDING_CODE,
    CodexNativeBridgeState,
    CodexStartupFailure,
    CodexSteeredInput,
    acknowledge_steered_input,
    cancel_pending_mcp_startup,
    clear_active_turn_id_if_matches,
    clear_pending_shell_command,
    discard_steered_input,
    mark_shell_command_pending,
    mcp_startup_waiting_detail,
    mirror_applied_codex_settings,
    read_bridge_startup_error,
    read_bridge_startup_failure,
    read_bridge_startup_timeout,
    read_bridge_state,
    read_bridge_state_result,
    read_codex_config_effort,
    read_codex_config_model,
    read_mcp_startup,
    read_unmirrored_codex_settings,
    reconcile_shell_command_state,
    record_acknowledged_turn_id,
    record_steered_input,
)
from omnigent.harnesses.codex_native.shell_input import (
    native_shell_command_is_authorized,
)
from omnigent.harnesses.codex_native.shell_input import (
    shell_command_from_content as _shell_command_from_content,
)
from omnigent.inner.codex_goal_command import (
    goal_objective_from_content,
    goal_objective_length_error,
)
from omnigent.inner.executor import (
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ExecutorWait,
    InjectionDeliveryAmbiguous,
    Message,
    NativeTurnAcceptance,
    TextChunk,
    ToolSpec,
    TurnComplete,
)
from omnigent.inner.native_attachments import (
    FRAMEWORK_NOTICE_BLOCK_TYPE,
    attachment_reference_line,
    codex_resize_metadata_path,
    framework_notices,
    materialize_attachment,
    parse_data_uri,
    unresolved_attachment_marker,
    uses_filesystem_delivery,
)
from omnigent.native.input_diagnostics import (
    current_input_attributes,
    log_input_event,
    with_input_attributes,
)
from omnigent.process_logging import log_once
from omnigent.util.reasoning_effort import (
    CODEX_NATIVE_EFFORTS,
    effort_for_model_switch,
    validate_effort,
)

_logger = logging.getLogger(__name__)

_LEGACY_BRIDGE_STATE_WAIT_SECONDS = 60.0
_BRIDGE_STATE_FAST_POLL_SECONDS = 0.05
_BRIDGE_STATE_FAST_POLL_WINDOW_SECONDS = 2.0
_BRIDGE_STATE_SLOW_POLL_SECONDS = 0.25
# Turn starts awaiting Codex's acknowledgment, by bridge directory. An interrupt
# that finds no recorded turn waits for the start to record the one Codex accepted.
_TURN_STARTS_IN_FLIGHT: dict[Path, asyncio.Event] = {}
_CODEX_STARTUP_WAIT_MESSAGE = (
    "Codex is still starting in this session's terminal. Your message will be sent "
    "once it's ready, so you don't need to send it again."
)
# Large-thread compaction can take longer than a minute. Retain refused input
# through a bounded recovery window while still honoring cancellation and rebinds.
_COMPACTION_WAIT_TIMEOUT_SECONDS = 240.0
_DELIVERY_RPC_TIMEOUT_SECONDS = 30.0
_GOAL_RPC_TIMEOUT_SECONDS = 30.0
_DELIVERY_RECEIPT_TIMEOUT_SECONDS = 2.0
# A draining app-server finishes its active turn, then exits for the runner to
# replace. Refused input waits this long after the exit for a ready replacement.
_CODEX_DRAIN_REPLACEMENT_WAIT_SECONDS = 60.0
_MAX_CODEX_TEXT_INPUT_CHARS = 1 << 20
_CODEX_COMPACTING_FAILURE = CodexStartupFailure(
    message="Codex is still compacting, so this message was not delivered.",
    code="codex_compacting",
    title="Codex is compacting",
    remediation="Wait for compaction to finish, then send your message again.",
)
_CODEX_STEER_INTERRUPTED_FAILURE = CodexStartupFailure(
    message="Codex stopped the turn before reading this message, so it was not delivered.",
    code="codex_steer_interrupted",
    title="Codex stopped the turn",
    remediation="Send your message again.",
)
_CODEX_PROVIDER_CHANGED_FAILURE = CodexStartupFailure(
    message="Codex rejected this message because the conversation's model provider "
    "differs from, or is missing in, its current configuration.",
    code="codex_provider_changed",
    title="Codex provider configuration changed",
    remediation="Select and configure the intended provider, restart the session terminal, "
    "then retry this message.",
)
_CODEX_PROJECT_CONFIG_INVALID_FAILURE = CodexStartupFailure(
    message="Codex could not read this project's hooks configuration, so this message "
    "was not delivered.",
    code="codex_project_config_invalid",
    title="Codex project configuration needs attention",
    remediation="Check that the project's .codex path is a directory and its config.toml "
    "is readable, then retry this message.",
)
_CODEX_DELIVERY_UNCONFIRMED_FAILURE = CodexStartupFailure(
    message="Codex did not confirm this message. It may already be running.",
    code="codex_delivery_unconfirmed",
    title="Codex delivery is unconfirmed",
    remediation="Check the native terminal for the message before sending it again.",
)
_CODEX_SETTINGS_UPDATE_FAILED = CodexStartupFailure(
    message="Codex did not confirm the model settings, so this message was not delivered.",
    code="codex_settings_update_failed",
    title="Codex model settings unconfirmed",
    remediation="Check the model settings in the native terminal, then retry this message. "
    "The settings may already have changed.",
)
_CODEX_SHELL_AUTHORIZATION_REQUIRED = CodexStartupFailure(
    message="This shell command was not delivered because the server did not authorize "
    "native shell execution.",
    code="codex_shell_authorization_required",
    title="Shell command authorization required",
    remediation="Update the Omnigent server and runner, then send the command again "
    "as the session owner.",
)


def _input_too_large_failure(actual_chars: int, max_chars: int) -> CodexStartupFailure:
    """Describe Codex refusing a message over its input limit."""
    sizes = (
        f" ({actual_chars:,} characters; the limit is {max_chars:,})"
        if actual_chars and max_chars
        else ""
    )
    return CodexStartupFailure(
        message=f"This message is too long for Codex{sizes}, so it was not delivered.",
        code="codex_input_too_large",
        title="Message too long",
        remediation="Shorten the message or attach large content as a file, then send it again.",
    )


class _CodexNativeInputUndelivered(RuntimeError):
    """Delivery stopped before native input was submitted or resubmitted."""

    def __init__(self, failure: CodexStartupFailure, *, preserve_session: bool = False) -> None:
        self.failure = failure
        self.preserve_session = preserve_session
        super().__init__(failure.message)


class _CodexSteerInterrupted(_CodexNativeInputUndelivered):
    """Codex interrupted the steered turn before reading the input."""


class _CodexAppServerDraining(_CodexNativeInputUndelivered):
    """Codex refused the input because its app-server is draining to restart."""

    def __init__(self) -> None:
        super().__init__(CODEX_APP_SERVER_STOPPED)


class _DrainRefusal:
    """Absorb a drain refusal so the turn can wait for a replacement outside the lock."""

    def __init__(self) -> None:
        self.refused = False
        self.replacement_expired = False

    async def __aenter__(self) -> None:
        self.refused = False

    async def __aexit__(
        self, exc_type: object, exc: BaseException | None, traceback: object
    ) -> bool:
        self.refused = isinstance(exc, _CodexAppServerDraining)
        return self.refused


class _CodexNativeSettingsUpdateFailed(RuntimeError):
    """A settings request failed before any native input was submitted."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        super().__init__(str(error))


async def _wait_for_bridge_state(
    bridge_dir: Path,
    *,
    waited_seconds: float,
    max_wait_seconds: float,
    startup_timeout_observed: bool,
) -> tuple[CodexNativeBridgeState | None, float, float, bool]:
    """Poll startup files quickly at first, then back off to a modest cadence."""
    state = read_bridge_state(bridge_dir)
    while state is None and waited_seconds < max_wait_seconds:
        if read_bridge_startup_error(bridge_dir) is not None:
            break
        poll_interval = (
            _BRIDGE_STATE_FAST_POLL_SECONDS
            if waited_seconds < _BRIDGE_STATE_FAST_POLL_WINDOW_SECONDS
            else _BRIDGE_STATE_SLOW_POLL_SECONDS
        )
        sleep_seconds = min(poll_interval, max_wait_seconds - waited_seconds)
        await asyncio.sleep(sleep_seconds)
        waited_seconds += sleep_seconds
        state = read_bridge_state(bridge_dir)
        if state is not None:
            break
        if not startup_timeout_observed:
            advertised_wait_seconds = _bridge_state_wait_seconds(bridge_dir)
            if advertised_wait_seconds > _LEGACY_BRIDGE_STATE_WAIT_SECONDS:
                extended_wait_seconds = max(
                    max_wait_seconds,
                    waited_seconds + advertised_wait_seconds,
                )
                _logger.debug(
                    "Codex bridge-state wait extended from %.2f to %.2f seconds by startup marker",
                    max_wait_seconds,
                    extended_wait_seconds,
                )
                max_wait_seconds = extended_wait_seconds
                startup_timeout_observed = True
    return state, waited_seconds, max_wait_seconds, startup_timeout_observed


def _codex_startup_pending(bridge_dir: Path) -> bool:
    """Return whether the runner records Codex as still starting behind a live pane."""
    failure = read_bridge_startup_failure(bridge_dir)
    return failure is not None and failure.code == CODEX_STARTUP_PENDING_CODE


async def _wait_out_codex_startup(
    bridge_dir: Path, *, session_id: str | None, announce: bool
) -> AsyncIterator[ExecutorEvent]:
    """
    Hold a message while Codex is still starting, until its thread starts or startup fails.

    The runner keeps waiting for the thread past its budget while the pane is
    alive, so the message waits with it instead of failing. A sign-in prompt,
    a pane exit or the launch ending replaces the record and ends the hold; a
    cancelled turn ends it with nothing delivered.

    :param bridge_dir: Native Codex bridge directory.
    :param session_id: Omnigent session the message belongs to, for logging.
    :param announce: Whether to tell the chat why the message waits, once per turn.
    :returns: Async iterator yielding the wait notice when *announce* is set,
        then :class:`ExecutorWait` after each check.
    """
    held_at = asyncio.get_running_loop().time()
    _logger.info(
        "Codex is still starting; holding the message until its thread starts",
        extra=with_input_attributes(debug_event("codex_input_held", session_id=session_id)),
    )
    if announce:
        yield TextChunk(text=_CODEX_STARTUP_WAIT_MESSAGE)
    while read_bridge_state(bridge_dir) is None and _codex_startup_pending(bridge_dir):
        yield ExecutorWait()
        await asyncio.sleep(_BRIDGE_STATE_SLOW_POLL_SECONDS)
    _logger.info(
        "Codex startup hold ended",
        extra=with_input_attributes(
            debug_event(
                "codex_input_hold_ended",
                session_id=session_id,
                held_ms=round((asyncio.get_running_loop().time() - held_at) * 1000),
                bridge_state_ready=read_bridge_state(bridge_dir) is not None,
            )
        ),
    )


async def _hold_through_codex_drain(
    bridge_dir: Path,
    drained: CodexNativeBridgeState,
    refusal: _DrainRefusal,
    *,
    session_id: str | None,
) -> AsyncIterator[ExecutorEvent]:
    """
    Hold input Codex refused while draining, until a replacement app-server can take it.

    A draining app-server refuses new input until its active turn finishes and
    it exits; the runner then relaunches it while this turn holds. The hold ends
    when a replacement publishes its bridge state or records a startup failure.
    It sets ``refusal.replacement_expired`` instead once the app-server has been
    gone for :data:`_CODEX_DRAIN_REPLACEMENT_WAIT_SECONDS`, or the relaunch's
    longer advertised startup budget, without a ready replacement.

    :param bridge_dir: Native Codex bridge directory.
    :param drained: Bridge state of the app-server that refused the input.
    :param refusal: Refusal whose ``replacement_expired`` records the outcome.
    :param session_id: Omnigent session the message belongs to, for logging.
    :returns: Async iterator yielding :class:`ExecutorWait` after each check.
    """
    loop = asyncio.get_running_loop()
    held_at = loop.time()
    gone_at: float | None = None
    outcome = "replaced"
    _logger.info(
        "Codex app-server is draining; holding the message for its replacement",
        extra=with_input_attributes(
            debug_event("codex_input_held", session_id=session_id, stage="app_server_draining")
        ),
    )
    while True:
        current = read_bridge_state(bridge_dir)
        failure = read_bridge_startup_failure(bridge_dir)
        if current is not None and not _codex_binding_matches(current, drained):
            break
        if current is None and failure is not None and failure.code != CODEX_STARTUP_PENDING_CODE:
            outcome = "startup_failed"
            break
        # A cleared state is the relaunch starting, still within the stopped server's deadline.
        if current is None or (
            failure is not None and failure.code == CODEX_APP_SERVER_STOPPED.code
        ):
            now = loop.time()
            gone_at = now if gone_at is None else gone_at
            allowance = _bridge_state_wait_seconds(
                bridge_dir, minimum=_CODEX_DRAIN_REPLACEMENT_WAIT_SECONDS
            )
            if now - gone_at >= allowance:
                refusal.replacement_expired = True
                outcome = "not_replaced"
                break
        yield ExecutorWait()
        await asyncio.sleep(_BRIDGE_STATE_SLOW_POLL_SECONDS)
    _logger.info(
        "Codex drain hold ended",
        extra=with_input_attributes(
            debug_event(
                "codex_input_hold_ended",
                session_id=session_id,
                stage="app_server_draining",
                held_ms=round((loop.time() - held_at) * 1000),
                outcome=outcome,
            )
        ),
    )


def _bridge_state_wait_seconds(
    bridge_dir: Path, *, minimum: float = _LEGACY_BRIDGE_STATE_WAIT_SECONDS
) -> float:
    """Return *minimum* or the advertised configured-command budget, whichever is longer."""
    configured_timeout = read_bridge_startup_timeout(bridge_dir)
    if configured_timeout is None:
        return minimum
    return max(minimum, configured_timeout + CODEX_NATIVE_STARTUP_PUBLICATION_GRACE_SECONDS)


# Bridge-state fields that identify one native session binding.
_CODEX_BINDING_FIELDS = ("session_id", "thread_id", "socket_path", "codex_home")


def _codex_binding_matches(
    current: CodexNativeBridgeState, expected: CodexNativeBridgeState
) -> bool:
    """Whether *current* still names the session binding *expected* was read from."""
    return all(
        getattr(current, field) == getattr(expected, field) for field in _CODEX_BINDING_FIELDS
    )


def _require_codex_binding(bridge_dir: Path, expected: CodexNativeBridgeState) -> None:
    """Refuse unsent input when an await outlives the original session binding."""
    current = read_bridge_state(bridge_dir)
    if current is None or not _codex_binding_matches(current, expected):
        raise _CodexNativeInputUndelivered(
            CodexStartupFailure(
                message="Codex native session changed before this message could be delivered.",
                remediation="Send the message again in the current session.",
            ),
            preserve_session=True,
        )


async def _connect_to_app_server(state: CodexNativeBridgeState) -> CodexAppServerClient | None:
    """
    Connect to the bridge's app-server, or return ``None`` when it is unreachable.

    A socket/handshake failure or explicit drain refusal during initialization
    leaves the turn provably undelivered. Other protocol failures remain the
    caller's responsibility.
    Any other exit, a cancel included, closes the half-open client first.

    :param state: Bridge state naming the app-server transport.
    :returns: A connected client, or ``None`` when the connection was refused or lost.
    :raises _CodexAppServerDraining: If Codex refused initialization while draining.
    """
    client = client_for_transport(
        state.socket_path,
        client_name="omnigent-codex-native",
    )
    connected = False
    try:
        await client.connect()
        connected = True
        return client
    except CodexAppServerResponseError as exc:
        if not is_server_draining_error(exc):
            raise
        _logger.warning(
            "Codex native app-server rejected initialization while draining",
            extra=with_input_attributes(
                debug_event(
                    "codex_app_server_draining",
                    session_id=state.session_id,
                    thread_id=state.thread_id,
                    rpc_error_code=exc.code,
                    stage="initialize",
                    outcome="refused",
                )
            ),
        )
        raise _CodexAppServerDraining() from exc
    except (OSError, WebSocketException):
        _logger.exception(
            "Codex native app-server unreachable: socket=%s",
            state.socket_path,
            extra=debug_event(
                "codex_app_server_unreachable",
                session_id=state.session_id,
                thread_id=state.thread_id,
            ),
        )
        return None
    finally:
        if not connected:
            with contextlib.suppress(Exception):
                await client.close()


_NativeDeliveryMethod = Literal["turn/start", "turn/steer", "thread/shellCommand"]
_DELIVERY_STAGES: dict[str, str] = {
    "turn/start": "turn_start",
    "turn/steer": "turn_steer",
    "thread/shellCommand": "shell_command",
}


async def _native_delivery_request(
    client: CodexAppServerClient,
    method: _NativeDeliveryMethod,
    params: CodexParams,
    state: CodexNativeBridgeState,
    *,
    bridge_dir: Path,
) -> CodexMessage | None:
    """Reconnect once after an authoritative refusal; never retry socket loss."""
    _require_codex_binding(bridge_dir, state)
    try:
        return await _native_delivery_request_once(
            client, method, params, state, bridge_dir=bridge_dir
        )
    except CodexAppServerResponseError as error:
        if not is_server_draining_error(error):
            raise
        log_input_event(
            _logger,
            "codex_native_delivery_reconnecting",
            session_id=state.session_id,
            thread_id=state.thread_id,
            requested_native_turn_id=state.active_turn_id,
            stage=_DELIVERY_STAGES[method],
            outcome="server_draining",
            rpc_error_code=error.code,
        )
        try:
            await client.close()
            await client.connect()
        except Exception as exc:
            # The rejected request cannot have delivered input, and reconnecting
            # does not send any. Keep the sender's copy if this step fails.
            if isinstance(exc, CodexAppServerResponseError) and is_server_draining_error(exc):
                raise _CodexAppServerDraining() from exc
            raise _CodexNativeInputUndelivered(CODEX_APP_SERVER_STOPPED) from exc
        _require_codex_binding(bridge_dir, state)
        # A second refusal still proves non-delivery. Transport failure after
        # this submission remains ambiguous and cannot authorize another retry.
        try:
            return await _native_delivery_request_once(
                client, method, params, state, bridge_dir=bridge_dir
            )
        except CodexAppServerResponseError as second_error:
            if is_server_draining_error(second_error):
                raise _CodexAppServerDraining() from second_error
            raise


async def _read_native_delivery_receipt(
    client: CodexAppServerClient,
    state: CodexNativeBridgeState,
    *,
    bridge_dir: Path,
    client_message_id: str,
    requested_turn_id: str | None,
) -> str | None:
    """Confirm input identity from native history without submitting or changing a turn."""

    def same_session() -> bool:
        current = read_bridge_state(bridge_dir)
        return (
            current is not None
            and current.session_id == state.session_id
            and current.thread_id == state.thread_id
            and current.socket_path == state.socket_path
        )

    try:
        async with asyncio.timeout(_DELIVERY_RECEIPT_TIMEOUT_SECONDS):
            if not same_session():
                return None
            await client.close()
            await client.connect()
            response = await client.request(
                "thread/read", {"threadId": state.thread_id, "includeTurns": True}
            )
            if not same_session():
                return None
            result = _json_object(response.get("result"))
            thread = _json_object(result.get("thread")) if result is not None else None
            if thread is None or thread.get("id") != state.thread_id:
                return None
            turns = thread.get("turns")
            if not isinstance(turns, list):
                return None
            for value in turns:
                turn = _json_object(value)
                if turn is None:
                    continue
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    continue
                if requested_turn_id is not None and turn_id != requested_turn_id:
                    continue
                items = turn.get("items")
                if not isinstance(items, list):
                    continue
                for value in items:
                    item = _json_object(value)
                    if (
                        item is not None
                        and item.get("type") == "userMessage"
                        and item.get("clientId") == client_message_id
                        and isinstance(item.get("id"), str)
                        and item["id"]
                    ):
                        return turn_id
    except (TimeoutError, OSError, RuntimeError, WebSocketException):
        # A missing/unreadable receipt leaves delivery uncertain; it never permits replay.
        _logger.debug("Codex delivery receipt unavailable", exc_info=True)
    finally:
        # The read-only probe must not add another close wait after its deadline.
        client.discard_transport()
    return None


def _turn_input_client_message_id() -> str | None:
    """:returns: The id Codex echoes as ``userMessage.clientId`` for this input, if any."""
    value = current_input_attributes().get("delivery_attempt_id")
    return value if isinstance(value, str) and value else None


async def _native_delivery_request_once(
    client: CodexAppServerClient,
    method: _NativeDeliveryMethod,
    params: CodexParams,
    state: CodexNativeBridgeState,
    *,
    bridge_dir: Path,
) -> CodexMessage | None:
    """Pair each RPC attempt with its result; ``None`` means a receipt confirmed a lost reply."""
    attempt_id = uuid.uuid4().hex
    stage = _DELIVERY_STAGES[method]
    expected = params.get("expectedTurnId") if method == "turn/steer" else None
    requested_turn_id = expected if isinstance(expected, str) else None
    requested_thread = params.get("threadId")
    thread_id = requested_thread if isinstance(requested_thread, str) else None
    # Only turn input carries an idempotency key; a shell command's receipt has
    # no userMessage item, so a lost shell ack stays ambiguous without a probe.
    client_message_id = (
        _turn_input_client_message_id() if method in ("turn/start", "turn/steer") else None
    )
    if client_message_id is not None and thread_id == state.thread_id:
        params = {**params, "clientUserMessageId": client_message_id}
    else:
        client_message_id = None
    log_input_event(
        _logger,
        "codex_native_delivery_attempt",
        session_id=state.session_id,
        native_rpc_attempt_id=attempt_id,
        stage=stage,
        thread_id=thread_id,
        native_turn_id=requested_turn_id,
        requested_native_turn_id=requested_turn_id,
    )
    try:
        # Turn input is acknowledged before execution; shell RPCs may await completion.
        timeout = _DELIVERY_RPC_TIMEOUT_SECONDS if method in {"turn/start", "turn/steer"} else None
        async with asyncio.timeout(timeout):
            response = await client.request(method, params)
    except BaseException as exc:
        outcome = "rpc_error"
        if isinstance(exc, asyncio.CancelledError):
            outcome = "cancelled"
        elif isinstance(exc, TimeoutError):
            outcome = "timeout"
        elif isinstance(exc, CodexAppServerResponseError) and is_server_draining_error(exc):
            outcome = "rpc_rejected_draining"
        elif isinstance(exc, CodexAppServerResponseError) and is_compaction_steer_refusal(exc):
            outcome = "rpc_rejected_compacting"
        elif isinstance(exc, CodexAppServerResponseError) and input_too_large_limits(exc):
            outcome = "rpc_rejected_input_too_large"
        log_input_event(
            _logger,
            "codex_native_delivery_finished",
            session_id=state.session_id,
            native_rpc_attempt_id=attempt_id,
            stage=stage,
            thread_id=thread_id,
            native_turn_id=requested_turn_id,
            requested_native_turn_id=requested_turn_id,
            outcome=outcome,
            exception_type=type(exc).__name__,
            rpc_error_code=exc.code if isinstance(exc, CodexAppServerResponseError) else None,
        )
        if isinstance(exc, (OSError, WebSocketException)):
            # A failed delivery connection cannot hold up the independent receipt read.
            client.discard_transport()
            if isinstance(client_message_id, str):
                confirmed_turn = await _read_native_delivery_receipt(
                    client,
                    state,
                    bridge_dir=bridge_dir,
                    client_message_id=client_message_id,
                    requested_turn_id=requested_turn_id,
                )
                if confirmed_turn is not None:
                    log_input_event(
                        _logger,
                        "codex_native_delivery_finished",
                        session_id=state.session_id,
                        native_rpc_attempt_id=attempt_id,
                        stage=stage,
                        thread_id=thread_id,
                        requested_native_turn_id=requested_turn_id,
                        native_turn_id=confirmed_turn,
                        outcome="native_receipt_confirmed",
                    )
                    # The forwarder owns current turn state; this receipt can already be old.
                    return None
            raise InjectionDeliveryAmbiguous(str(exc)) from exc
        raise
    result = _json_object(response.get("result"))
    if method == "turn/start":
        turn = _json_object(result.get("turn")) if result is not None else None
        turn_id = turn.get("id") if turn is not None else None
    else:
        turn_id = result.get("turnId") if result is not None else None
    native_turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
    # A shell command's ack is empty; its turn arrives later via turn/started.
    accepted = native_turn_id is not None or method == "thread/shellCommand"
    log_input_event(
        _logger,
        "codex_native_delivery_finished",
        session_id=state.session_id,
        native_rpc_attempt_id=attempt_id,
        stage=stage,
        thread_id=thread_id,
        requested_native_turn_id=requested_turn_id,
        native_turn_id=native_turn_id,
        outcome="rpc_accepted" if accepted else "rpc_accepted_missing_turn_id",
    )
    return response


async def _start_codex_turn(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    settings_overrides: Mapping[str, object],
) -> NativeTurnAcceptance | None:
    """Apply optional settings and start one Codex turn on an idle thread."""
    settings_overrides = dict(settings_overrides)
    # Settings applied while their config write failed are recorded beside the config.
    unmirrored = await asyncio.to_thread(read_unmirrored_codex_settings, bridge_dir)
    model = (
        settings_overrides.get("model")
        or unmirrored.get("model")
        or await asyncio.to_thread(read_codex_config_model, bridge_dir)
    )
    effort = (
        settings_overrides.get("effort")
        or unmirrored.get("effort")
        or await asyncio.to_thread(read_codex_config_effort, bridge_dir)
    )
    if isinstance(model, str) and isinstance(effort, str):
        resolved_effort = await resolve_codex_effort_for_model(
            client, effort, model, transport=state.socket_path
        )
        if resolved_effort != effort:
            settings_overrides["effort"] = resolved_effort
    elif isinstance(effort, str):
        log_once(
            _logger,
            logging.INFO,
            "Codex effort %s has no known model; skipping capability validation",
            effort,
        )
    if settings_overrides:
        _require_codex_binding(bridge_dir, state)
        try:
            async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
                await client.request(
                    "thread/settings/update",
                    {
                        "threadId": state.thread_id,
                        **settings_overrides,
                    },
                )
        except (CodexAppServerResponseError, OSError, WebSocketException) as exc:
            if isinstance(exc, CodexAppServerResponseError) and is_server_draining_error(exc):
                raise _CodexAppServerDraining() from exc
            raise _CodexNativeSettingsUpdateFailed(exc) from exc
        _require_codex_binding(bridge_dir, state)
        # The forwarder and a fresh forwarder state (thread resume / reconnect)
        # re-read config.toml, so mirror what applied; without it they would
        # revert a composer pick to the stale launch value.
        switched = {
            key: value
            for key in ("model", "effort")
            if isinstance(value := settings_overrides.get(key), str) and value
        }
        failed = await asyncio.to_thread(mirror_applied_codex_settings, bridge_dir, switched)
        for key, value in failed.items():
            _logger.warning("Failed to mirror codex %s switch into config.toml: %s", key, value)
    acknowledged = asyncio.Event()
    _TURN_STARTS_IN_FLIGHT[bridge_dir] = acknowledged
    try:
        turn_id = await _request_codex_turn_start(client, bridge_dir, state, input_items)
    finally:
        acknowledged.set()
        if _TURN_STARTS_IN_FLIGHT.get(bridge_dir) is acknowledged:
            del _TURN_STARTS_IN_FLIGHT[bridge_dir]
    if turn_id is None:
        return None
    return NativeTurnAcceptance(
        session_id=state.session_id,
        thread_id=state.thread_id,
        response_id=f"codex_{turn_id}",
    )


def _turn_start_params(
    state: CodexNativeBridgeState, input_items: list[dict[str, object]]
) -> dict[str, object]:
    """Build ``turn/start`` params that run *input_items* in the session's local environment."""
    return {
        "threadId": state.thread_id,
        "input": input_items,
        "environments": [
            {
                "environmentId": "local",
                "cwd": state.cwd or str(Path.cwd()),
            }
        ],
    }


async def _request_codex_turn_start(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
) -> str | None:
    """
    Send ``turn/start`` and record the turn id Codex acknowledges.

    :param client: Connected app-server client.
    :param bridge_dir: Native Codex bridge directory.
    :param state: Bridge state the turn starts on.
    :param input_items: Codex input items, e.g. ``[{"type": "text", "text": "hi"}]``.
    :returns: The acknowledged turn id, e.g. ``"turn_123"``, or ``None`` without one.
    """
    response = await _native_delivery_request(
        client,
        "turn/start",
        _turn_start_params(state, input_items),
        state,
        bridge_dir=bridge_dir,
    )
    result = _json_object(response.get("result")) if response is not None else None
    turn = _json_object(result.get("turn")) if result is not None else None
    turn_id = turn.get("id") if turn is not None else None
    if not isinstance(turn_id, str) or not turn_id:
        return None
    if record_acknowledged_turn_id(bridge_dir, state, turn_id):
        _logger.info("Codex native started turn: turn_id=%s", turn_id)
    else:
        _logger.info(
            "Codex native turn start acknowledged after the active turn changed: turn_id=%s",
            turn_id,
        )
    return turn_id


async def _steer_codex_turn(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
) -> NativeTurnAcceptance | None:
    """
    Steer one bridge-recorded active Codex turn.

    :raises _CodexSteerInterrupted: When the turn was interrupted before
        Codex read the input and before its acknowledgement was recorded.
    """
    assert state.active_turn_id is not None
    client_message_id = _turn_input_client_message_id()
    if client_message_id is not None:
        # Recorded before sending, so an interrupt that beats the acknowledgement is noticed.
        record_steered_input(
            bridge_dir,
            CodexSteeredInput(
                turn_id=state.active_turn_id,
                client_message_id=client_message_id,
                turn_start_params={
                    **_turn_start_params(state, input_items),
                    "clientUserMessageId": client_message_id,
                },
                status="sent",
            ),
        )
    try:
        response = await _native_delivery_request(
            client,
            "turn/steer",
            {
                "threadId": state.thread_id,
                "expectedTurnId": state.active_turn_id,
                "input": input_items,
            },
            state,
            bridge_dir=bridge_dir,
        )
    except BaseException:
        if client_message_id is not None:
            discard_steered_input(bridge_dir, client_message_id)
        raise
    result = _json_object(response.get("result")) if response is not None else None
    turn_id = result.get("turnId") if result is not None else None
    if not isinstance(turn_id, str) or not turn_id:
        if client_message_id is not None:
            discard_steered_input(bridge_dir, client_message_id)
        return None
    if record_acknowledged_turn_id(bridge_dir, state, turn_id):
        _logger.info("Codex native steered active turn: turn_id=%s", turn_id)
    else:
        _logger.info(
            "Codex native steer acknowledged after the active turn changed: turn_id=%s",
            turn_id,
        )
    if client_message_id is not None and acknowledge_steered_input(
        bridge_dir, client_message_id, turn_id
    ):
        await _raise_if_interrupted_steer_unread(
            client, state=state, turn_id=turn_id, client_message_id=client_message_id
        )
    return NativeTurnAcceptance(
        session_id=state.session_id,
        thread_id=state.thread_id,
        response_id=f"codex_{turn_id}",
    )


async def _raise_if_interrupted_steer_unread(
    client: CodexAppServerClient,
    *,
    state: CodexNativeBridgeState,
    turn_id: str,
    client_message_id: str,
) -> None:
    """
    Report a steer its interrupted turn dropped before Codex read it.

    :raises _CodexSteerInterrupted: When the turn's items lack the input.
    :raises InjectionDeliveryAmbiguous: When the turn's items are unavailable,
        so a re-delivery could duplicate a message Codex read.
    """
    try:
        async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
            read_client_ids = await read_turn_user_message_client_ids(
                client, thread_id=state.thread_id, turn_id=turn_id
            )
    except (TimeoutError, OSError, RuntimeError, WebSocketException) as exc:
        raise InjectionDeliveryAmbiguous(f"interrupted turn {turn_id} unreadable") from exc
    if read_client_ids is None:
        raise InjectionDeliveryAmbiguous(f"interrupted turn {turn_id} items unavailable")
    if client_message_id not in read_client_ids:
        raise _CodexSteerInterrupted(_CODEX_STEER_INTERRUPTED_FAILURE, preserve_session=True)


# Bound reconciliation after shell submission before releasing the injection lock.
_SHELL_TURN_WAIT_SECONDS = 2.0
_SHELL_TURN_POLL_SECONDS = 0.25
_SHELL_COMPLETION_WAIT_SECONDS = 60.0
_SHELL_RECONCILIATION_RPC_SECONDS = 2.0
_CODEX_SHELL_WAIT_FAILURE = CodexStartupFailure(
    message="Codex has not confirmed that the shell command finished, "
    "so this message was not delivered.",
    code="codex_shell_busy",
    title="Waiting for the shell command",
    remediation="Check the native terminal, then send the message again "
    "after the shell command finishes.",
)


async def _run_codex_shell_command(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    command: str,
) -> None:
    """Run a web ``!command`` in the thread's shell, inside any active turn."""
    if not native_shell_command_is_authorized(command):
        raise _CodexNativeInputUndelivered(_CODEX_SHELL_AUTHORIZATION_REQUIRED)
    state = await _wait_for_shell_completion(client, bridge_dir, state)
    request_id = uuid.uuid4().hex
    if not mark_shell_command_pending(bridge_dir, state, request_id):
        raise _CodexNativeInputUndelivered(_CODEX_SHELL_WAIT_FAILURE)
    try:
        await _native_delivery_request(
            client,
            "thread/shellCommand",
            {"threadId": state.thread_id, "command": command},
            state,
            bridge_dir=bridge_dir,
        )
    except (CodexAppServerResponseError, _CodexNativeInputUndelivered):
        clear_pending_shell_command(bridge_dir, request_id)
        raise
    await _wait_for_shell_completion(
        client, bridge_dir, state, wait_seconds=_SHELL_TURN_WAIT_SECONDS, require_idle=False
    )
    _logger.info("Codex native submitted user shell command")


async def _reconcile_shell_command(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    timeout_seconds: float,
) -> None:
    """Probe the current turn without adding input or draining queued shell requests."""
    expected_turn_id = f"omnigent-shell-fence-{uuid.uuid4().hex}"
    try:
        async with asyncio.timeout(timeout_seconds):
            await client.request(
                "turn/steer",
                {"threadId": state.thread_id, "expectedTurnId": expected_turn_id, "input": []},
            )
    except CodexAppServerResponseError as error:
        if error.code != -32600:
            return
        if error.message == "no active turn to steer":
            reconcile_shell_command_state(bridge_dir, state, None)
            return
        prefix = f"expected active turn id `{expected_turn_id}` but found `"
        message = error.message or ""
        if message.startswith(prefix) and message.endswith("`"):
            active_turn_id = message[len(prefix) : -1]
            if active_turn_id and "`" not in active_turn_id:
                reconcile_shell_command_state(bridge_dir, state, active_turn_id)
    except (TimeoutError, OSError, RuntimeError, WebSocketException):
        _logger.debug("Codex shell reconciliation remains unresolved", exc_info=True)


async def _wait_for_shell_completion(
    client: CodexAppServerClient,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    *,
    wait_seconds: float | None = None,
    require_idle: bool = True,
) -> CodexNativeBridgeState:
    """Retain prompts until a standalone shell turn can no longer swallow steering.

    An idle thread can still have a queued shell command. During the bounded
    post-submit wait, let the bridge observe a turn change before probing it.
    A short command can start and finish between reads, advancing the revision.
    """
    deadline = asyncio.get_running_loop().time() + (
        _SHELL_COMPLETION_WAIT_SECONDS if wait_seconds is None else wait_seconds
    )
    while True:
        current = read_bridge_state(bridge_dir)
        if current is None or not _codex_binding_matches(current, state):
            if not require_idle:
                return state
            raise _CodexNativeInputUndelivered(
                CodexStartupFailure(
                    message="Codex native session changed while waiting for the shell command; "
                    "this message was not delivered.",
                    remediation="Send the message again in the current session.",
                ),
                preserve_session=True,
            )
        if current.pending_shell_command_id is None and current.active_shell_turn_id is None:
            return current
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            if not require_idle:
                return current
            raise _CodexNativeInputUndelivered(_CODEX_SHELL_WAIT_FAILURE)
        awaiting_start = (
            not require_idle
            and current.pending_shell_parent_turn_id is None
            and current.active_turn_revision == state.active_turn_revision
        )
        if not awaiting_start:
            await _reconcile_shell_command(
                client, bridge_dir, current, min(_SHELL_RECONCILIATION_RPC_SECONDS, remaining)
            )
        remaining = deadline - asyncio.get_running_loop().time()
        await asyncio.sleep(min(_SHELL_TURN_POLL_SECONDS, max(0, remaining)))


async def _set_codex_goal(client: CodexAppServerClient, *, thread_id: str, objective: str) -> None:
    """Distinguish uncertain goal setup from undelivered objective input."""
    try:
        async with asyncio.timeout(_GOAL_RPC_TIMEOUT_SECONDS):
            await client.request(
                "thread/goal/set", {"threadId": thread_id, "objective": objective}
            )
    except Exception as exc:
        if isinstance(exc, CodexAppServerResponseError):
            if is_server_draining_error(exc):
                raise _CodexAppServerDraining() from exc
            failure = CodexStartupFailure(message=f"Codex goal request failed: {exc}")
        else:
            detail = "request timed out" if isinstance(exc, TimeoutError) else str(exc)
            failure = CodexStartupFailure(
                message=f"Codex goal setup may have succeeded: {detail}. "
                "The objective input was not delivered.",
                remediation="Open Goal to inspect the current goal before resending this message.",
            )
        raise _CodexNativeInputUndelivered(
            failure,
            preserve_session=True,
        ) from exc


async def _inject_codex_turn(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    settings_overrides: Mapping[str, object],
) -> NativeTurnAcceptance | None:
    """Retain input while a standalone shell or explicitly refused compaction settles."""
    state = await _wait_for_shell_completion(client, bridge_dir, state)
    try:
        return await _inject_codex_turn_once(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=input_items,
            settings_overrides=settings_overrides,
        )
    except CodexAppServerResponseError as error:
        if state.active_turn_id is None or not is_compaction_steer_refusal(error):
            raise
    recovered_state = await _wait_for_compaction_turn(bridge_dir, state)
    try:
        return await _inject_codex_turn_once(
            client,
            bridge_dir=bridge_dir,
            state=recovered_state,
            input_items=input_items,
            settings_overrides=settings_overrides,
        )
    except (CodexAppServerResponseError, _CodexNativeInputUndelivered):
        raise
    except Exception as exc:
        # Codex may have accepted the resubmitted input before its reply was lost.
        raise InjectionDeliveryAmbiguous(str(exc)) from exc


async def _wait_for_compaction_turn(
    bridge_dir: Path, state: CodexNativeBridgeState
) -> CodexNativeBridgeState:
    """Wait for the rejected turn to settle without clearing a live native turn."""
    deadline = asyncio.get_running_loop().time() + _COMPACTION_WAIT_TIMEOUT_SECONDS
    log_input_event(
        _logger,
        "codex_native_compaction_wait",
        session_id=state.session_id,
        thread_id=state.thread_id,
        native_turn_id=state.active_turn_id,
        stage="compaction",
        outcome="waiting",
    )
    outcome = "error"
    try:
        while True:
            current = read_bridge_state(bridge_dir)
            if current is None or not _codex_binding_matches(current, state):
                outcome = "session_changed"
                raise _CodexNativeInputUndelivered(
                    CodexStartupFailure(
                        message="Codex native session changed while waiting for compaction; "
                        "this message was not delivered.",
                        remediation="Send the message again in the current session.",
                    )
                )
            if current.active_turn_id != state.active_turn_id:
                outcome = "settled"
                return current
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                outcome = "timed_out"
                raise _CodexNativeInputUndelivered(_CODEX_COMPACTING_FAILURE)
            await asyncio.sleep(min(_BRIDGE_STATE_SLOW_POLL_SECONDS, remaining))
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        log_input_event(
            _logger,
            "codex_native_compaction_wait",
            session_id=state.session_id,
            thread_id=state.thread_id,
            native_turn_id=state.active_turn_id,
            stage="compaction",
            outcome=outcome,
        )


async def _inject_codex_turn_once(
    client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    input_items: list[dict[str, object]],
    settings_overrides: Mapping[str, object],
) -> NativeTurnAcceptance | None:
    """Steer an active turn or start one, recovering one proven stale steer."""
    if state.active_turn_id is None:
        return await _start_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=input_items,
            settings_overrides=settings_overrides,
        )

    expected_turn_id = state.active_turn_id
    try:
        return await _steer_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=input_items,
        )
    except CodexAppServerResponseError as error:
        if not is_stale_active_turn_error(error):
            raise
    except _CodexSteerInterrupted:
        _logger.info(
            "Codex native steer was dropped by interrupted turn %s; delivering it again",
            expected_turn_id,
        )

    # Codex authoritatively says A is no longer the active turn (it ended, or a
    # newer turn B replaced it). Clear A only if it is still the bridge's value;
    # a concurrent turn/started(B) must survive this recovery.
    clear_active_turn_id_if_matches(bridge_dir, expected_turn_id)
    recovered_state = read_bridge_state(bridge_dir)
    if recovered_state is None or recovered_state.session_id != state.session_id:
        raise RuntimeError("Codex native bridge changed while recovering a stale turn")
    if recovered_state.active_turn_id is not None:
        _logger.info(
            "Codex native stale steer raced with a newer turn; steering turn_id=%s",
            recovered_state.active_turn_id,
        )
        return await _steer_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=recovered_state,
            input_items=input_items,
        )
    _logger.info("Codex native reconciled completed stale turn: turn_id=%s", expected_turn_id)
    return await _start_codex_turn(
        client,
        bridge_dir=bridge_dir,
        state=recovered_state,
        input_items=input_items,
        settings_overrides=settings_overrides,
    )


class CodexNativeExecutor(Executor):
    """
    Harness-side executor for ``omnigent codex`` web UI turns.

    :param bridge_dir: Optional bridge directory override. ``None``
        reads :data:`CODEX_NATIVE_BRIDGE_DIR_ENV_VAR`.
    """

    def __init__(self, bridge_dir: Path | None = None) -> None:
        self._bridge_dir = bridge_dir or _bridge_dir_from_env()
        self._request_session_id = _request_session_id_from_env()
        # Serializes injection into the shared native Codex thread.
        # ``run_turn`` (initiating message) and ``enqueue_session_message``
        # (mid-turn steering) run concurrently against this one cached
        # instance. Each reads the active turn id, decides
        # ``turn/start`` vs ``turn/steer``, makes the RPC, then writes
        # the new turn id back. Without this lock two concurrent
        # injections race that read-decide-write — both can see "no
        # active turn" and double-start, or clobber ``active_turn_id``.
        # See designs/NATIVE_INJECTION_SERIALIZATION.md. Relies on the
        # adapter caching one executor per conversation.
        self._inject_lock = asyncio.Lock()

    def supports_streaming(self) -> bool:
        """:returns: ``False`` because output is emitted by the native forwarder."""
        return False

    def supports_live_message_queue(self) -> bool:
        """:returns: ``True`` because active turns accept ``turn/steer``."""
        return True

    def preserves_message_content_blocks(self) -> bool:
        """:returns: ``True`` to preserve attachments and text provenance when steering."""
        return True

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        """
        Steer an active native Codex turn.

        :param session_key: Adapter session key. The native bridge is
            per conversation, so this value is only used for API parity.
        :param content: User-supplied content, usually a string.
        :returns: ``True`` when Codex accepted the steering message.
        """
        del session_key
        if goal_objective_from_content(content) is not None:
            # Keep goal setup in run_turn so a refused live message cannot replay it.
            return False
        input_items = _content_to_input_items(content, self._bridge_dir)
        if not input_items:
            return False
        # Serialized against run_turn so the read-decide-RPC-write below
        # is atomic with respect to the initiating-message injection.
        async with self._inject_lock:
            state = read_bridge_state(self._bridge_dir)
            if state is None or not _session_is_active(state.session_id, self._request_session_id):
                _logger.info("Codex native injection skipped: bridge state missing or inactive")
                return False
            if state.active_turn_id is None:
                _logger.info("Codex native injection skipped: no active turn")
                return False
            try:
                client = await _connect_to_app_server(state)
            except _CodexAppServerDraining:
                # The runner re-delivers a refused message as a turn, which waits out the drain.
                return False
            if client is None:
                return False
            try:
                _require_codex_binding(self._bridge_dir, state)
                shell_command = _shell_command_from_content(content)
                if shell_command is not None:
                    await _run_codex_shell_command(
                        client, bridge_dir=self._bridge_dir, state=state, command=shell_command
                    )
                else:
                    await _inject_framework_context(client, state, content)
                    await _inject_codex_turn(
                        client,
                        bridge_dir=self._bridge_dir,
                        state=state,
                        input_items=input_items,
                        settings_overrides={},
                    )
            except Exception as exc:
                ambiguous = isinstance(exc, InjectionDeliveryAmbiguous)
                _logger.warning(
                    "Codex native turn/steer failed",
                    exc_info=True,
                    extra=with_input_attributes(
                        debug_event(
                            "codex_turn_injection_failed",
                            session_id=state.session_id,
                            turn_id=state.active_turn_id,
                            initial_native_turn_id=state.active_turn_id,
                            thread_id=state.thread_id,
                            rpc_error_code=exc.code
                            if isinstance(exc, CodexAppServerResponseError)
                            else None,
                            stage="native_rpc",
                            outcome="ambiguous" if ambiguous else "error",
                        )
                    ),
                )
                if ambiguous:
                    raise
                return False
            finally:
                await client.close()
            return True

    async def interrupt_session(self, session_key: str) -> bool:
        """
        Interrupt the active native Codex turn and any in-flight MCP startup.

        Stop means "stop everything": the active turn (which codex may be
        holding back until MCP startup settles) is interrupted with its
        recorded turn id, and a still-pending MCP startup round is
        cancelled the way the Codex TUI does — ``turn/interrupt`` with an
        empty turn id (its ``startup_interrupt``). Either alone also works:
        no recorded turn cancels just the startup; no pending startup
        interrupts just the turn. A turn start awaiting Codex's acknowledgment is
        waited for, so the turn Codex accepted is the one interrupted.

        :param session_key: Adapter session key. Unused because the
            bridge is per conversation.
        :returns: ``True`` when an interrupt or a startup cancel was sent.
        """
        del session_key
        state = read_bridge_state(self._bridge_dir)
        turn_start = _TURN_STARTS_IN_FLIGHT.get(self._bridge_dir)
        if state is not None and state.active_turn_id is None and turn_start is not None:
            # Codex may have accepted a turn whose id the start is about to record.
            await turn_start.wait()
            state = read_bridge_state(self._bridge_dir)
        if state is None:
            return False
        # Flip the local map first: the cancelled record is what the web
        # band and turn-error text read, even if Codex never acknowledges.
        # Unlike the runner's Stop handler, the flipped map is not
        # published here — the inner process has no server client; web
        # Stop routes through the runner handler, which does publish.
        pending = cancel_pending_mcp_startup(self._bridge_dir)
        if state.active_turn_id is None and not pending:
            return False
        client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native",
        )
        await client.connect()
        try:
            if pending:
                # Startup interrupt first and best-effort: the local
                # cancel above already updated what Omnigent shows, and a
                # failure here must not block the active-turn interrupt.
                try:
                    await client.request(
                        "turn/interrupt",
                        {"threadId": state.thread_id, "turnId": ""},
                    )
                except Exception:  # the local cancel above already took effect.
                    _logger.warning("Codex native MCP startup interrupt failed", exc_info=True)
                _logger.info("Codex native MCP startup cancelled: %s", ", ".join(pending))
            if state.active_turn_id is not None:
                try:
                    await client.request(
                        "turn/interrupt",
                        {
                            "threadId": state.thread_id,
                            "turnId": state.active_turn_id,
                        },
                    )
                except CodexAppServerResponseError as error:
                    # The recorded turn already ended or was replaced by a
                    # newer one, so there is nothing left to interrupt — not a
                    # failure. The local cancel map was already flipped above.
                    if not is_stale_active_turn_error(error):
                        raise
                    # Drop the stale record unless a newer turn/started already
                    # replaced it.
                    clear_active_turn_id_if_matches(self._bridge_dir, state.active_turn_id)
                    _logger.info(
                        "Codex native interrupt skipped: recorded turn %s already superseded (%s)",
                        state.active_turn_id,
                        error.message,
                    )
        finally:
            await client.close()
        return True

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """
        Send the latest user message to the native Codex app-server.

        :param messages: Conversation history in executor message
            shape. The latest user message is delivered to Codex.
        :param tools: Tool schemas from Omnigent. Ignored here;
            native Codex owns its own tool surface.
        :param system_prompt: System prompt from the agent spec. Native
            startup instructions are configured before the app-server launches.
        :param config: Per-turn executor config. Its ``model`` and
            ``extra["reasoning_effort"]`` (carrying the Omnigent web
            ``/model`` pick) are applied via a ``thread/settings/update``
            request ahead of ``turn/start``; everything else is ignored
            by this bridge.
        :returns: Async iterator yielding one terminal event. While the runner
            records Codex as still starting, it first yields a wait notice and
            keep-alives (see :func:`_wait_out_codex_startup`). Input refused by a
            draining app-server is held the same way and resent once to its
            replacement (see :func:`_hold_through_codex_drain`); a second
            refusal reports the app-server as stopped. After any wait for
            Codex, one more :class:`ExecutorWait` precedes the submission so the
            adapter can honor a Stop that arrived meanwhile.
        """
        del tools, system_prompt
        settings_overrides = _model_effort_overrides(config)
        latest_user_content = _latest_user_content(messages)
        try:
            side_question = side_chat.side_chat_question_from_content(latest_user_content)
        except OmnigentError as exc:
            yield ExecutorError(
                message=exc.message, code=exc.code, undelivered=True, preserve_session=True
            )
            return
        shell_command = _shell_command_from_content(latest_user_content)
        if shell_command is not None and not native_shell_command_is_authorized(shell_command):
            failure = _CODEX_SHELL_AUTHORIZATION_REQUIRED
            yield ExecutorError(
                message=failure.message,
                code=failure.code,
                title=failure.title,
                remediation=failure.remediation,
                undelivered=True,
                preserve_session=True,
            )
            return
        goal_objective = goal_objective_from_content(latest_user_content)
        if goal_objective is not None:
            # Reject over-long objectives here so the app-server's raw
            # JSON-RPC -32600 error never reaches the user.
            length_error = goal_objective_length_error(goal_objective)
            if length_error is not None:
                yield ExecutorError(message=length_error, undelivered=True, preserve_session=True)
                return
        input_items: list[dict[str, object]] = (
            [{"type": "text", "text": goal_objective}]
            if goal_objective is not None
            else _content_to_input_items(latest_user_content, self._bridge_dir)
        )
        if not input_items:
            yield ExecutorError(message="Codex native turn had no user input to send")
            return
        # Wait for the bridge to boot OUTSIDE the injection lock. Poll quickly
        # during the expected startup window, then back off. Once state exists,
        # the decision/RPC/write below runs under the lock — re-reading state
        # so it's atomic with respect to a steer that landed during the wait.
        state = read_bridge_state(self._bridge_dir)
        waited_seconds = 0.0
        max_wait_seconds = _LEGACY_BRIDGE_STATE_WAIT_SECONDS
        startup_timeout_observed = False
        if state is None:
            max_wait_seconds = _bridge_state_wait_seconds(self._bridge_dir)
            startup_timeout_observed = max_wait_seconds > _LEGACY_BRIDGE_STATE_WAIT_SECONDS
            if startup_timeout_observed:
                _logger.debug(
                    "Codex bridge-state wait extended from %.2f to %.2f seconds by startup marker",
                    _LEGACY_BRIDGE_STATE_WAIT_SECONDS,
                    max_wait_seconds,
                )

        error_msg: str | None = None
        startup_failure: CodexStartupFailure | None = None
        undelivered = False
        delivery_unconfirmed = False
        preserve_session = False
        native_acceptance: NativeTurnAcceptance | None = None
        framework_context_injected = False
        startup_wait_announced = False
        waited_for_codex = False
        drain_refusal = _DrainRefusal()
        drain_held = False
        while True:
            if state is None:
                waited_for_codex = True
                (
                    state,
                    waited_seconds,
                    max_wait_seconds,
                    startup_timeout_observed,
                ) = await _wait_for_bridge_state(
                    self._bridge_dir,
                    waited_seconds=waited_seconds,
                    max_wait_seconds=max_wait_seconds,
                    startup_timeout_observed=startup_timeout_observed,
                )
            if state is None and _codex_startup_pending(self._bridge_dir):
                async for wait_event in _wait_out_codex_startup(
                    self._bridge_dir,
                    session_id=self._request_session_id,
                    announce=not startup_wait_announced,
                ):
                    yield wait_event
                startup_wait_announced = True
                state = read_bridge_state(self._bridge_dir)
                if state is None and read_bridge_startup_error(self._bridge_dir) is None:
                    # The record cleared ahead of the bridge state (a sign-in finished
                    # just then): wait for the state with a fresh budget, as at launch.
                    waited_seconds = 0.0
                    max_wait_seconds = _bridge_state_wait_seconds(self._bridge_dir)
                    continue
            if waited_for_codex and state is not None:
                # Stop is seen only between events: let the adapter look before submitting.
                yield ExecutorWait()

            # No client-side wait for Codex MCP startup: the app-server accepts
            # ``turn/start`` mid-startup and defers execution until the round
            # settles (verified against codex 0.142.5), so sending immediately
            # is safe. The web UI's MCP-startup band explains the wait.

            # Serialized against enqueue_session_message: the
            # turn/start-vs-turn/steer decision, the RPC, and the
            # active_turn_id write must be atomic with respect to mid-turn
            # steering. The terminal event is yielded after the lock releases.
            async with self._inject_lock, drain_refusal:
                state_read = read_bridge_state_result(self._bridge_dir)
                state = state_read.state
                if state is None:
                    startup_error = read_bridge_startup_error(self._bridge_dir)
                    if startup_error is None and not startup_timeout_observed:
                        # The runner may publish the configured-command marker
                        # in the instant after the wait's final re-read, or
                        # while a steer held this lock. Re-read once more
                        # before surfacing the generic miss and resume the
                        # bounded wait — the allowance is still granted at
                        # most once — so the executor keeps outwaiting a
                        # forwarder healthily inside its advertised budget.
                        advertised_wait_seconds = _bridge_state_wait_seconds(self._bridge_dir)
                        if advertised_wait_seconds > _LEGACY_BRIDGE_STATE_WAIT_SECONDS:
                            extended_wait_seconds = max(
                                max_wait_seconds,
                                waited_seconds + advertised_wait_seconds,
                            )
                            _logger.debug(
                                "Codex bridge-state wait extended from %.2f to %.2f "
                                "seconds by startup marker",
                                max_wait_seconds,
                                extended_wait_seconds,
                            )
                            max_wait_seconds = extended_wait_seconds
                            startup_timeout_observed = True
                            continue
                    # A record with a semantic code is user-facing as written: the
                    # runner already phrased the cause and the next step.
                    startup_failure = (
                        read_bridge_startup_failure(self._bridge_dir) if startup_error else None
                    )
                    if (
                        startup_failure is not None
                        and startup_failure.code == CODEX_STARTUP_PENDING_CODE
                    ):
                        # Recorded again since the hold ended: hold once more, keeping no
                        # still-starting cause for a later, unrelated failure to report.
                        startup_failure = None
                        continue
                    if startup_failure is not None and not startup_failure.code:
                        startup_failure = None
                    error_msg = (
                        startup_failure.message
                        if startup_failure is not None
                        else f"Codex native thread never started: {startup_error}"
                        if startup_error
                        else "Codex native bridge state is missing"
                    )
                    _logger.info(
                        "Codex native bridge unavailable before input delivery",
                        extra=with_input_attributes(
                            debug_event(
                                "codex_bridge_state_unavailable",
                                session_id=self._request_session_id,
                                bridge_state_status=state_read.status,
                                bridge_state_errno=state_read.os_errno,
                                wait_sleep_ms=round(waited_seconds * 1000),
                                wait_budget_ms=round(max_wait_seconds * 1000),
                                startup_wait_extended=startup_timeout_observed,
                                startup_error_present=startup_error is not None,
                                startup_failure_coded=startup_failure is not None,
                            )
                        ),
                    )
                    undelivered = True
                elif not _session_is_active(state.session_id, self._request_session_id):
                    error_msg = "Codex native session is no longer active"
                    undelivered = True
                elif (client := await _connect_to_app_server(state)) is None:
                    # Nothing reached the app-server, so the sender's copy is the only record.
                    startup_failure = CODEX_APP_SERVER_STOPPED
                    error_msg = startup_failure.message
                    undelivered = True
                else:
                    try:
                        _require_codex_binding(self._bridge_dir, state)
                        if shell_command is not None:
                            await _run_codex_shell_command(
                                client,
                                bridge_dir=self._bridge_dir,
                                state=state,
                                command=shell_command,
                            )
                        elif side_question is not None:
                            # /side opens an ephemeral fork as its own sub-agent chat.
                            # The fork must happen on the forwarder's connection —
                            # it owns the fork's event stream, while this client
                            # closes as soon as the turn is submitted — so hand the
                            # question over and leave the main thread untouched.
                            side_chat.request_side_chat(self._bridge_dir, side_question)
                        else:
                            if goal_objective is not None:
                                await _set_codex_goal(
                                    client, thread_id=state.thread_id, objective=goal_objective
                                )
                            framework_context_injected = (
                                framework_context_injected
                                or await _inject_framework_context(
                                    client, state, latest_user_content
                                )
                            )
                            native_acceptance = await _inject_codex_turn(
                                client,
                                bridge_dir=self._bridge_dir,
                                state=state,
                                input_items=input_items,
                                settings_overrides=settings_overrides,
                            )
                    except _CodexAppServerDraining:
                        raise
                    except Exception as exc:
                        settings_update_failed = isinstance(exc, _CodexNativeSettingsUpdateFailed)
                        if isinstance(exc, _CodexNativeSettingsUpdateFailed):
                            exc = exc.error
                            startup_failure = _CODEX_SETTINGS_UPDATE_FAILED
                            if isinstance(exc, CodexAppServerResponseError) and exc.message:
                                startup_failure = replace(
                                    startup_failure,
                                    message=f"{startup_failure.message}\n\n{exc.message}",
                                )
                            undelivered = True
                            preserve_session = True
                        if isinstance(exc, InjectionDeliveryAmbiguous):
                            startup_failure = _CODEX_DELIVERY_UNCONFIRMED_FAILURE
                            delivery_unconfirmed = True
                        elif isinstance(exc, _CodexNativeInputUndelivered):
                            startup_failure = exc.failure
                            undelivered = True
                            preserve_session = exc.preserve_session
                        elif (
                            codex_resume_required_model_provider(exc) is not None
                            or codex_resume_unconfigured_model_provider(exc) is not None
                        ):
                            startup_failure = _CODEX_PROVIDER_CHANGED_FAILURE
                            undelivered = True
                            preserve_session = True
                        elif is_project_hooks_config_refusal(exc):
                            startup_failure = _CODEX_PROJECT_CONFIG_INVALID_FAILURE
                            undelivered = True
                            preserve_session = True
                        elif isinstance(
                            exc, CodexAppServerResponseError
                        ) and is_server_draining_error(exc):
                            startup_failure = CODEX_APP_SERVER_STOPPED
                            undelivered = True
                        elif isinstance(
                            exc, CodexAppServerResponseError
                        ) and is_compaction_steer_refusal(exc):
                            startup_failure = _CODEX_COMPACTING_FAILURE
                            undelivered = True
                        elif isinstance(exc, CodexAppServerResponseError) and (
                            limits := input_too_large_limits(exc)
                        ):
                            # Codex validated and refused the input; the session is unaffected.
                            startup_failure = _input_too_large_failure(*limits)
                            undelivered = True
                            preserve_session = True
                        _logger.exception(
                            "Codex native turn injection failed",
                            extra=with_input_attributes(
                                debug_event(
                                    "codex_turn_injection_failed",
                                    session_id=state.session_id,
                                    turn_id=state.active_turn_id,
                                    initial_native_turn_id=state.active_turn_id,
                                    thread_id=state.thread_id,
                                    rpc_error_code=(
                                        exc.code
                                        if isinstance(exc, CodexAppServerResponseError)
                                        else None
                                    ),
                                    stage="settings_update"
                                    if settings_update_failed
                                    else "native_rpc",
                                    outcome="undelivered" if undelivered else "error",
                                )
                            ),
                        )
                        error_msg = (
                            startup_failure.message
                            if startup_failure is not None
                            else f"Codex native executor error: {exc}"
                        )
                        # Name the servers a still-unsettled MCP startup is
                        # blocked on — the most common cause of an injection
                        # failure this early in the session's life.
                        waiting = mcp_startup_waiting_detail(read_mcp_startup(self._bridge_dir))
                        if waiting and not undelivered:
                            error_msg = f"{error_msg} ({waiting})"
                    finally:
                        await client.close()
            if drain_refusal.refused:
                if not drain_held and state is not None:
                    drain_held = True
                    async for wait_event in _hold_through_codex_drain(
                        self._bridge_dir, state, drain_refusal, session_id=self._request_session_id
                    ):
                        yield wait_event
                    if not drain_refusal.replacement_expired:
                        # The replacement's bridge state, or its startup failure, is recorded.
                        state = None
                        continue
                # Nothing took over the refused input, so keep the sender's copy.
                startup_failure = CODEX_APP_SERVER_STOPPED
                error_msg = startup_failure.message
                undelivered = True
            break
        if error_msg is not None:
            yield ExecutorError(
                message=error_msg,
                code=startup_failure.code if startup_failure is not None else None,
                title=startup_failure.title if startup_failure is not None else None,
                remediation=startup_failure.remediation if startup_failure is not None else None,
                # Transport loss after submission stays ambiguous unless Codex
                # explicitly rejected the input.
                undelivered=undelivered,
                framework_context_injected=framework_context_injected or None,
                # Failed delivery does not own cancellation of an independent native turn.
                preserve_session=preserve_session
                or delivery_unconfirmed
                or (
                    startup_failure is not None
                    and startup_failure.code
                    in {"codex_shell_busy", "codex_shell_authorization_required"}
                )
                or (undelivered and state is not None and state.active_turn_id is not None),
            )
        else:
            yield TurnComplete(
                response=None,
                native_acceptance=native_acceptance,
                framework_context_injected=framework_context_injected or None,
            )


def _model_effort_overrides(config: ExecutorConfig | None) -> dict[str, object]:
    """
    Build Codex ``thread/settings/update`` model / reasoning-effort overrides.

    A model or reasoning-effort change selected in the Omnigent web UI is
    applied to the running native thread via a ``thread/settings/update``
    request (whose ``ThreadSettingsUpdateParams`` carries ``model`` and
    ``effort``); the change persists to this and later turns. ``turn/start``
    itself takes no model/effort — its params are input/context only — which
    is why the picker was previously a no-op. The runner threads the web
    ``/model`` pick into ``config.model`` and the effort into
    ``config.extra["reasoning_effort"]`` (see
    :class:`~omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter`).
    When neither is pinned the override dict is empty and the native
    thread keeps its launch-pinned model — so this is a no-op for
    sessions that never touch the web picker.

    :param config: Per-turn executor config, or ``None``.
    :returns: Override dict for ``thread/settings/update`` params, e.g.
        ``{"model": "gpt-5.3-codex", "effort": "high"}``. Empty when
        nothing is pinned.
    """
    if config is None:
        return {}
    overrides: dict[str, object] = {}
    model = config.model
    if isinstance(model, str) and model:
        overrides["model"] = model
    raw_effort = config.extra.get("reasoning_effort")
    try:
        effort = validate_effort(raw_effort, "codex", CODEX_NATIVE_EFFORTS)
    except ValueError:
        # A bad effort must not sink the turn — drop it and keep Codex's
        # current effort rather than failing the whole dispatch.
        _logger.warning("Ignoring unsupported codex reasoning effort: %r", raw_effort)
        effort = None
    model_str = model if isinstance(model, str) and model else None
    # A model switch inherits config.toml's effort (the user's xhigh default),
    # which the switched-to model may reject (GLM has no xhigh). Guard the live
    # turn: clamp an explicit effort, and when none was requested but the model
    # caps below the codex default, send that ceiling so the turn does not 400.
    effort = effort_for_model_switch(effort, model_str)
    if effort:
        overrides["effort"] = effort
    return overrides


def _bridge_dir_from_env() -> Path:
    """
    Resolve the native Codex bridge directory from harness spawn env.

    :returns: Bridge directory path.
    :raises RuntimeError: If the env var is missing.
    """
    raw = os.environ.get(CODEX_NATIVE_BRIDGE_DIR_ENV_VAR, "").strip()
    if not raw:
        raise RuntimeError(f"{CODEX_NATIVE_BRIDGE_DIR_ENV_VAR} is required")
    return Path(raw)


def _request_session_id_from_env() -> str | None:
    """
    Resolve the Omnigent session id that requested this harness process.

    :returns: Omnigent session id, e.g. ``"conv_abc123"``, or ``None``.
    """
    raw = os.environ.get(CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR, "").strip()
    return raw or None


def _session_is_active(session_id: str, request_session_id: str | None) -> bool:
    """
    Return whether this harness may inject into the native thread.

    :param session_id: Session id from bridge state.
    :param request_session_id: Session id from harness spawn env.
    :returns: ``True`` when injection is allowed.
    """
    return request_session_id is None or request_session_id == session_id


def _latest_user_content(messages: list[Message]) -> object:
    """
    Return the latest user message content.

    :param messages: Executor message list.
    :returns: The latest user content, or ``None`` when absent.
    """
    for message in reversed(messages):
        if message.get("role") == "user":
            return message.get("content")
    return None


async def _inject_framework_context(
    client: CodexAppServerClient, state: CodexNativeBridgeState, content: object
) -> bool:
    """Keep server-written context out of the native user's prompt and transcript echo."""
    notices = (
        framework_notices(
            [block for block in content if isinstance(block, dict) and "context" in block]
        )
        if isinstance(content, list)
        else []
    )
    if not notices:
        return False
    try:
        async with asyncio.timeout(_DELIVERY_RPC_TIMEOUT_SECONDS):
            await client.request(
                "thread/inject_items",
                {
                    "threadId": state.thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": "\n\n".join(notices)}],
                        }
                    ],
                },
            )
    except CodexAppServerResponseError as exc:
        _logger.warning(
            "Codex rejected framework context injection; continuing without it: %s", exc
        )
        return False
    except (TimeoutError, OSError, RuntimeError, WebSocketException) as exc:
        raise _CodexNativeInputUndelivered(
            CodexStartupFailure(
                message="Codex did not confirm this message's context, so the message "
                "was not delivered.",
                remediation="Send this message again.",
            ),
            preserve_session=True,
        ) from exc
    return True


def _content_to_input_items(content: object, bridge_dir: Path) -> list[dict[str, object]]:
    """
    Normalize executor content into Codex app-server input items.

    Text becomes ``{"type": "text", "text": ...}``. Images are
    materialized to disk and referenced as
    ``{"type": "localImage", "path": ...}`` — sending the base64 data
    URI inline as text would blow past the app-server's 1 MiB input
    limit. Files inline their decoded text when they are textual;
    binary files are materialized and referenced by path in a text
    item so the model can open them with its tools. Text files also use
    that path when their combined text and the prompt exceed the input limit.

    :param content: Message content, e.g. a string or a list of content
        blocks like ``{"type": "input_text", "text": "..."}`` and
        ``{"type": "input_image", "image_url": "data:image/png;base64,..."}``.
    :param bridge_dir: Session bridge path identifying the attachment cache.
    :returns: Codex input item dicts.
    """
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        items: list[dict[str, object]] = []
        file_blocks: list[tuple[int, dict[str, object]]] = []
        for raw_block in content:
            block = _json_object(raw_block)
            if block is None:
                continue
            block_type = block.get("type")
            if block_type == FRAMEWORK_NOTICE_BLOCK_TYPE:
                _apply_resize_notice_to_latest_image(items, block.get("source_metadata"))
                continue
            if block_type in {"input_text", "text"}:
                text = block.get("text")
                if isinstance(text, str) and text:
                    items.append({"type": "text", "text": text})
            elif _requires_filesystem(block):
                # Delivery follows the stored filename, whichever block type the
                # client chose: a zip declared image/png still needs filesystem tools,
                # never a localImage codex would fail to open.
                items.append(
                    {
                        "type": "text",
                        "text": attachment_reference_line(block, bridge_dir),
                    }
                )
            elif block_type == "input_image":
                path = materialize_attachment(block, bridge_dir)
                if path is not None:
                    items.append({"type": "localImage", "path": str(path)})
                else:
                    items.append({"type": "text", "text": unresolved_attachment_marker(block)})
            elif block_type == "input_file":
                file_item = _file_block_to_input_item(block, bridge_dir)
                if file_item is not None:
                    file_data = block.get("file_data")
                    if isinstance(file_data, str) and file_data.startswith("data:text/"):
                        file_blocks.append((len(items), block))
                    items.append(file_item)
        if sum(len(text) for item in items if isinstance(text := item.get("text"), str)) > (
            _MAX_CODEX_TEXT_INPUT_CHARS
        ):
            for index, block in file_blocks:
                file_item = _file_block_to_input_item(block, bridge_dir, inline_text=False)
                if file_item is not None:
                    items[index] = file_item
        return items
    if content is None:
        return []
    return [{"type": "text", "text": json.dumps(content, ensure_ascii=True)}]


def _requires_filesystem(block: Mapping[str, object]) -> bool:
    """Whether *block* is a file that must be opened with filesystem tools."""
    filename = block.get("filename")
    return uses_filesystem_delivery(filename if isinstance(filename, str) else None, block)


def _apply_resize_notice_to_latest_image(
    items: list[dict[str, object]],
    source_metadata: object,
) -> None:
    """Attach resize metadata to the preceding Codex image path."""
    if items and items[-1].get("type") == "localImage":
        item = items[-1]
        path = item.get("path")
        if isinstance(path, str):
            item["path"] = str(codex_resize_metadata_path(Path(path), source_metadata))


def _file_block_to_input_item(
    block: Mapping[str, object],
    bridge_dir: Path,
    *,
    inline_text: bool = True,
) -> dict[str, object] | None:
    """
    Convert an ``input_file`` block into a Codex input item.

    The Codex app-server has no native file input item, so a textual
    file (``text/*``) is inlined as a ``text`` item. A binary file is
    materialized to disk and referenced by path in a ``text`` item so
    the model can open it with its tools. This keeps multi-megabyte
    base64 payloads out of the turn's text input.

    :param block: An ``input_file`` content block, expected to carry a
        ``file_data`` data URI, e.g.
        ``"data:text/plain;base64,aGVsbG8="``.
    :param bridge_dir: Session bridge path identifying the attachment cache.
    :param inline_text: Whether text files fit in the turn's text budget.
    :returns: A Codex ``text`` input item; a visible could-not-load marker
        when normal delivery fails; or ``None`` for empty text or a failed
        optional spill, letting the caller retain its original inline item.
    """
    file_data = block.get("file_data")
    if inline_text and isinstance(file_data, str) and file_data.startswith("data:"):
        try:
            parsed = parse_data_uri(file_data)
            if parsed.mime_type.startswith("text/"):
                text = base64.b64decode(parsed.base64_payload).decode("utf-8", errors="replace")
                return {"type": "text", "text": text} if text else None
        except (ValueError, binascii.Error):
            _logger.warning("Failed to decode input_file data URI", exc_info=True)
    path = materialize_attachment(block, bridge_dir)
    if path is not None:
        # Marker format is load-bearing: codex echoes this text item back
        # in the mirrored user message, and title seeding strips lines
        # matching _ATTACHMENT_MARKER_RE in
        # omnigent/entities/conversation.py. Keep in sync.
        return {"type": "text", "text": f"[Attached file: {path}]"}
    if not inline_text:
        return None
    return {"type": "text", "text": unresolved_attachment_marker(block)}


def _json_object(value: object) -> dict[str, object] | None:
    """Return a string-keyed JSON object, or ``None`` for other shapes."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("dict[str, object]", value)
