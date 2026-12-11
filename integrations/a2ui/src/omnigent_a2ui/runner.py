"""Runner side of the ``sys_a2ui_*`` tools: proxies to the session's ``/a2ui`` routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import Any

import httpx
from pydantic import ValidationError

from omnigent.harness_aliases import native_terminal_name
from omnigent_a2ui.protocol import WAIT_HARD_CAP_S
from omnigent_a2ui.tools import (
    A2UI_TOOL_NAMES,
    A2uiDeleteArguments,
    A2uiRenderArguments,
)

__all__ = ["A2UI_TOOL_NAMES", "execute_a2ui_tool"]

_TIMEOUT = httpx.Timeout(60.0, connect=30.0)
_NOT_ENABLED = "A2UI surfaces are not enabled on this Omnigent server"
# Extra time a /wait request gets over the wait itself, for the server's reply.
WAIT_HTTP_SLACK_S = 20.0
# How long a call spends telling the server it stopped waiting, or that it
# returns the user's action.
_NOTICE_TIMEOUT_S = 5.0
# The wait's budget counts from the tool call's start.
_clock = time.monotonic
# Both sets name native harnesses by ``native_terminal_name``, which folds every
# spelling of one (``pi-native``, ``native-pi``) into a single name.
# Harnesses that can't cancel or correlate a held tool call render without waiting.
_NO_WAIT_HARNESSES = frozenset({"pi"})
# Harnesses whose transcript mirror never records the tool output, so recovery can't
# find it there; the runner acknowledges what it returns instead. Every other harness
# leaves it to the transcript, which still recovers a call its turn abandoned.
_ACKNOWLEDGING_HARNESSES = frozenset({"codex", "cursor", "qwen", "kiro"})
STILL_OPEN_DETAIL = (
    "No action yet. The surface stays live; the user's action will arrive as a new message."
)
_NO_WAIT_DETAIL = (
    "This agent's harness can't hold a tool call open for the user, so it didn't wait."
    " The surface stays live; the user's action will arrive as a new message."
)
_logger = logging.getLogger(__name__)


def wait_budget(wait_seconds: float, elapsed: float) -> float:
    """Seconds a ``wait=true`` render waits, within the server's cap.

    The cap counts from the tool call's start, so ``elapsed`` (the render
    request's time) comes off it; with :data:`WAIT_HTTP_SLACK_S` on top, the
    whole call stays inside the native tool relay's budget.
    """
    return min(wait_seconds, max(1.0, WAIT_HARD_CAP_S - elapsed))


def _error(code: str, message: str) -> str:
    return json.dumps({"error": {"code": code, "message": message}})


def _parse(model: type[A2uiRenderArguments] | type[A2uiDeleteArguments], arguments: str) -> Any:
    try:
        return model.model_validate(json.loads(arguments or "{}"))
    except (ValueError, ValidationError) as exc:
        raise _InvalidArguments(str(exc)) from exc


class _InvalidArguments(Exception):
    pass


async def execute_a2ui_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    call_id: str | None,
    invocation_id: str | None,
    agent_name: str | None,
    harness: str | None = None,
) -> str:
    """Run one ``sys_a2ui_*`` call against the server and return the tool output.

    :param tool_name: ``"sys_a2ui_render"`` or ``"sys_a2ui_delete"``.
    :param arguments: The call's JSON arguments.
    :param call_id: The tool call id. With ``invocation_id`` it derives the
        ``op_id``, ``sha256(invocation_id:call_id)``, so a retried call returns
        its original result.
    :param invocation_id: The rendering invocation, recorded on the surface.
    :param agent_name: The producing agent's name, shown as the surface's producer.
    :param harness: The session's harness, e.g. ``"claude-native"``; one that
        can't hold a call open renders a ``wait=true`` batch without waiting.
    :returns: ``{"status": "rendered", "surfaces": [...]}``, for ``wait=true``
        ``{"status": "action", "action": {...}}`` or ``{"status": "still_open", ...}``,
        ``{"status": "closed", ...}`` or ``{"error": {"code", "message", ...}}``.
    """
    if server_client is None or not conversation_id:
        return _error("UNAVAILABLE", f"{tool_name} requires server access and a session id")
    started = _clock()
    # Call ids alone can repeat: some harnesses derive them from the call's content.
    op_id = (
        hashlib.sha256(f"{invocation_id or ''}:{call_id}".encode()).hexdigest()
        if call_id
        else uuid.uuid4().hex
    )
    base = f"/v1/sessions/{conversation_id}/a2ui"
    wait_seconds: float | None = None
    harness_name = native_terminal_name(harness)
    try:
        if tool_name == "sys_a2ui_render":
            render = _parse(A2uiRenderArguments, arguments)
            can_wait = harness_name not in _NO_WAIT_HARNESSES
            if render.wait:
                wait_seconds = render.wait_seconds
            path = f"{base}/render"
            body: dict[str, Any] = {
                "op_id": op_id,
                "messages": render.messages,
                "owner_invocation_id": invocation_id,
                "wait": render.wait and can_wait,
                "producer": {"kind": "tool", "name": agent_name or "agent"},
            }
        else:
            delete = _parse(A2uiDeleteArguments, arguments)
            path = f"{base}/surfaces/close"
            body = {"surface_id": delete.surface_id, "op_id": op_id}
    except _InvalidArguments as exc:
        return _error("VALIDATION_FAILED", f"invalid {tool_name} arguments: {exc}")
    try:
        response = await server_client.post(path, json=body, timeout=_TIMEOUT)
    except ValueError as exc:  # NaN or an infinity, which JSON can't carry
        return _error("VALIDATION_FAILED", f"invalid {tool_name} arguments: {exc}")
    except httpx.HTTPError as exc:
        return _error("UNAVAILABLE", f"{tool_name} could not reach the server: {exc}")
    result = _result(tool_name, body, response)
    if wait_seconds is None or "error" in json.loads(result):
        return result
    if not body["wait"]:
        return json.dumps({"status": "still_open", "detail": _NO_WAIT_DETAIL})
    waiter_id = response.json().get("waiter_id")
    if not isinstance(waiter_id, str):
        return json.dumps({"status": "still_open", "detail": STILL_OPEN_DETAIL})
    return await _wait_for_action(
        server_client,
        f"{base}/waiters/{waiter_id}",
        waiter_id,
        wait_budget(wait_seconds, elapsed=_clock() - started),
        acknowledge=harness_name in _ACKNOWLEDGING_HARNESSES,
    )


async def _wait_for_action(
    server_client: httpx.AsyncClient,
    waiter_url: str,
    waiter_id: str,
    budget: float,
    *,
    acknowledge: bool,
) -> str:
    """Long-poll the waiter.

    On interrupt or failure the waiter is released, so the action becomes a message.
    Recovery looks for the action result in the transcript, by the waiter it names:
    native harnesses call through a relay that knows no call id. With
    ``acknowledge``, for a harness that never records the output, the action is
    acknowledged before it is returned instead.
    """
    try:
        response = await server_client.post(
            f"{waiter_url}/wait",
            json={"timeout_s": budget},
            timeout=httpx.Timeout(budget + WAIT_HTTP_SLACK_S, connect=30.0),
        )
    except asyncio.CancelledError:
        await _release(server_client, waiter_url, "interrupt")
        raise
    except httpx.HTTPError:
        _logger.warning("a2ui: waiting on %s failed", waiter_url, exc_info=True)
        await _release(server_client, waiter_url, "timeout")
        return json.dumps({"status": "still_open", "detail": STILL_OPEN_DETAIL})
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code != 200 or not isinstance(payload, dict):
        await _release(server_client, waiter_url, "timeout")
        return json.dumps({"status": "still_open", "detail": STILL_OPEN_DETAIL})
    if payload.get("status") == "action" and isinstance(payload.get("action"), dict):
        lease = payload.get("lease")
        if acknowledge and isinstance(lease, int):
            await _acknowledge(server_client, waiter_url, lease)
        return json.dumps(
            {"status": "action", "waiter_id": waiter_id, "action": payload["action"]}
        )
    return json.dumps({"status": "still_open", "detail": STILL_OPEN_DETAIL})


async def _acknowledge(server_client: httpx.AsyncClient, waiter_url: str, lease: int) -> None:
    """Tell the server the action goes back as the tool result; a failure leaves it to recovery.

    A call that ends here instead releases the waiter, naming the ack's lease, so
    an ack the server already recorded is taken back: the result won't arrive.
    """
    try:
        await server_client.post(
            f"{waiter_url}/ack", json={"lease": lease}, timeout=_NOTICE_TIMEOUT_S
        )
    except httpx.HTTPError:
        _logger.warning("a2ui: acknowledging %s failed", waiter_url, exc_info=True)
    except BaseException:
        await _release(server_client, waiter_url, "interrupt", lease=lease)
        raise


async def _release(
    server_client: httpx.AsyncClient, waiter_url: str, reason: str, *, lease: int | None = None
) -> None:
    """Tell the server the call stopped waiting; bounded, and shielded from a second cancel.

    :param lease: The lease of an ack the call sent, which the release takes back.
    """
    body: dict[str, Any] = {"reason": reason}
    if lease is not None:
        body["lease"] = lease
    release = asyncio.ensure_future(
        server_client.post(f"{waiter_url}/release", json=body, timeout=_NOTICE_TIMEOUT_S)
    )
    try:
        await asyncio.wait_for(asyncio.shield(release), timeout=_NOTICE_TIMEOUT_S)
    except (TimeoutError, httpx.HTTPError):
        _logger.warning("a2ui: releasing %s failed", waiter_url, exc_info=True)


def _result(tool_name: str, body: dict[str, Any], response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if (
        response.status_code in (413, 422)
        and isinstance(payload, dict)
        and isinstance(payload.get("error"), dict)
    ):
        return json.dumps({"error": payload["error"]})
    if response.status_code == 404:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        reason = detail if isinstance(detail, str) and detail != "Not Found" else _NOT_ENABLED
        return _error("UNAVAILABLE", reason)
    if response.status_code != 200 or not isinstance(payload, dict):
        return _error("UNAVAILABLE", f"{tool_name} failed with HTTP {response.status_code}")
    if tool_name == "sys_a2ui_render":
        return json.dumps({"status": "rendered", "surfaces": payload.get("surfaces", [])})
    return json.dumps({"status": "closed", "surface_id": body["surface_id"], **payload})
