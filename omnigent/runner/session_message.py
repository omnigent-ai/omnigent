"""Adapt peer messages to the existing session event API."""

import json
from typing import Any, Literal

import httpx

from omnigent.errors import ErrorCode
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.session_host import normalize_session_id
from omnigent.tools.builtins.session_message import (
    INVALID_SESSION_MESSAGE_TARGET,
    PEER_MESSAGE_RUNNER_WAIT_S,
    SESSION_MESSAGE_MAX_CHARS,
    SESSION_MESSAGE_ROUTER_ALIASES,
    peer_session_messaging_enabled,
)
from omnigent.util.http_retry import clearly_unaccepted, retry_unaccepted

# A failed send's ``delivery``: "refused" when nothing was queued, "unconfirmed" when it
# may have been. Accepted sends return only the server's acknowledgement.
_Delivery = Literal["refused", "unconfirmed"]
_UNCONFIRMED_ERROR = "Delivery could not be confirmed; do not automatically resend"
# routes_events._refuse_offline_host_send and RunnerRouter.require_runtime_support
# raise these codes before dispatch can persist input; storage/runner unavailability can
# follow a save. A 429 comes from a rate limiter, which refuses before the handler runs.
_UNACCEPTED_RESPONSES = frozenset(
    {(503, ErrorCode.HOST_OFFLINE), (503, ErrorCode.RUNNER_CAPABILITY_MISMATCH)}
)
_PERSISTED_MESSAGE = "Runner is unreachable; message was persisted but could not be delivered."
_SEND_ATTEMPT_TIMEOUT_S = PEER_MESSAGE_RUNNER_WAIT_S + 30.0


def _server_error(response: httpx.Response) -> dict[str, Any]:
    """Read the server's structured error without trusting proxy response bodies."""
    try:
        body = response.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def _refused_unsaved(response: httpx.Response) -> bool:
    """Whether the server said it refused the message without saving it."""
    details = _server_error(response).get("details")
    return isinstance(details, dict) and details.get("saved") is False


def _send_was_not_accepted(error: httpx.HTTPError) -> bool:
    if clearly_unaccepted(error):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        if error.response.status_code == 429 or _refused_unsaved(error.response):
            return True
        code = _server_error(error.response).get("code")
        return (
            isinstance(code, str) and (error.response.status_code, code) in _UNACCEPTED_RESPONSES
        )
    return False


def _retryable_send_failure(error: httpx.HTTPError) -> bool:
    """A capability mismatch needs a runner upgrade; an unsaved refusal ended the server's wait."""
    return _send_was_not_accepted(error) and not (
        isinstance(error, httpx.HTTPStatusError)
        and (
            _server_error(error.response).get("code") == ErrorCode.RUNNER_CAPABILITY_MISMATCH
            or _refused_unsaved(error.response)
        )
    )


def _failed_send(error: str, delivery: _Delivery, **fields: str) -> str:
    """
    Build a failed send's tool result.

    :param error: What went wrong, e.g. ``"Session message refused"``.
    :param delivery: ``"refused"`` (nothing was queued) or ``"unconfirmed"`` (it may have been).
    :param fields: Extra string fields, e.g. ``detail`` with the server's refusal text.
    :returns: JSON such as ``{"error": "Session message refused", "delivery": "refused"}``.
    """
    return json.dumps({"error": error, "delivery": delivery, **fields})


async def execute_message_tool(
    args: dict[str, Any], client: httpx.AsyncClient | None, source_id: str | None
) -> str:
    """
    Send ``args["message"]`` to session ``args["session_id"]`` as session ``source_id``.

    :returns: The server's acknowledgement JSON (a boolean ``queued``) when it accepted
        the message, else an ``error`` with ``delivery`` saying whether it may be queued.
    """
    raw_target = args.get("session_id")
    alias = isinstance(raw_target, str) and raw_target.strip() in SESSION_MESSAGE_ROUTER_ALIASES
    try:
        target = raw_target.strip() if alias else normalize_session_id(raw_target)
    except ValueError:
        return _failed_send(INVALID_SESSION_MESSAGE_TARGET, "refused")
    message = args.get("message")
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > SESSION_MESSAGE_MAX_CHARS
    ):
        return _failed_send(
            f"Provide a non-blank message of 1–{SESSION_MESSAGE_MAX_CHARS} characters", "refused"
        )
    if client is None or source_id is None:
        return _failed_send("Session messaging requires an authenticated runner", "refused")
    if not peer_session_messaging_enabled():
        return _failed_send("Messaging other sessions is disabled on this runner", "refused")

    async def send(timeout: float) -> httpx.Response:
        path = f"/v1/sessions/{target}/events"
        payload = {"type": "session_message", "data": {"message": message}}
        headers = {
            ORCHESTRATION_SOURCE_HEADER: source_id,
            "x-omnigent-hold-when-host-offline": "on",
        }
        assert client is not None
        response = await client.post(path, headers=headers, json=payload, timeout=timeout)
        if response.status_code in (429, 503):
            response.raise_for_status()
        return response

    try:
        response = await retry_unaccepted(
            send,
            budget=60,
            retryable=_retryable_send_failure,
            min_attempt_timeout=_SEND_ATTEMPT_TIMEOUT_S,
        )
        if response.status_code >= 500 or response.status_code in (408, 429):
            raise httpx.HTTPError("Delivery acknowledgement unavailable")
    except httpx.HTTPError as error:
        if _send_was_not_accepted(error):
            if not _retryable_send_failure(error) and isinstance(error, httpx.HTTPStatusError):
                reason = _server_error(error.response).get("message")
                return _failed_send(
                    "Session message refused",
                    "refused",
                    detail=reason if isinstance(reason, str) else error.response.text[:1000],
                )
            return _failed_send("Session message was not accepted; retry later", "refused")
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 503:
            detail = _server_error(error.response)
            message = detail.get("message")
            if (
                detail.get("code") == ErrorCode.RUNNER_UNAVAILABLE
                and isinstance(message, str)
                and message.startswith(_PERSISTED_MESSAGE)
            ):
                return json.dumps(
                    {"queued": True, "detail": "Queued for delivery when the session reconnects"}
                )
        return _failed_send(_UNCONFIRMED_ERROR, "unconfirmed")
    except (TimeoutError, ValueError):
        return _failed_send(_UNCONFIRMED_ERROR, "unconfirmed")
    if response.is_error:
        if alias and response.status_code == 400:
            try:
                error = response.json().get("error", {})
                if (
                    error.get("code") == "invalid_input"
                    and error.get("message") == INVALID_SESSION_MESSAGE_TARGET
                ):
                    return _failed_send(INVALID_SESSION_MESSAGE_TARGET, "refused")
            except (ValueError, AttributeError):
                pass
        return _failed_send("Session message refused", "refused", detail=response.text[:1000])
    try:
        acknowledgement = response.json()
        if not isinstance(acknowledgement, dict) or not isinstance(
            acknowledgement.get("queued"), bool
        ):
            raise ValueError("Expected a delivery acknowledgement with boolean queued")
        if acknowledgement.get("denied") is True:
            acknowledgement["error"] = (
                f"Session message denied by policy: {acknowledgement.get('reason', 'Denied')}"
            )
            acknowledgement["delivery"] = "refused"
        return json.dumps(acknowledgement)
    except ValueError:
        return _failed_send(_UNCONFIRMED_ERROR, "unconfirmed")
