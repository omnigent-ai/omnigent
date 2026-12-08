"""OpenAI Realtime WebRTC negotiation and sideband WebSocket transport adapter.

Keeps vendor-specific wire framing, ``POST /v1/realtime/calls``, call hangup,
and sideband WebSocket helpers isolated from :mod:`omnigent.server.voice_live`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

from omnigent.server.voice import (
    build_tls_ssl_context,
    openai_wire_voice,
    to_websocket_base_url,
)
from omnigent.server.voice_stt import (
    VoiceProviderError,
    WsConnector,
    classify_provider_error,
)

_logger = logging.getLogger(__name__)

MAX_SDP_CHARS = 256 * 1024
SIDEBAND_SEND_TIMEOUT_S = 5.0
_CALL_ID_PATH_RE = re.compile(r"/v1/realtime/calls/([A-Za-z0-9_-]{1,128})")

HttpClientFactory = Callable[[httpx.Timeout, Any], httpx.AsyncClient]


def default_http_client(timeout: httpx.Timeout, verify: Any) -> httpx.AsyncClient:
    """Create a non-redirecting TLS-verified async HTTP client for OpenAI Realtime."""
    return httpx.AsyncClient(timeout=timeout, verify=verify, follow_redirects=False)


def extract_call_id(response: httpx.Response) -> str | None:
    """Extract a bounded OpenAI Realtime ``call_id`` from the ``Location`` header."""
    try:
        path = urlsplit(response.headers.get("location", "")).path
    except ValueError:
        return None
    match = _CALL_ID_PATH_RE.fullmatch(path)
    return match.group(1) if match else None


def build_realtime_session_config(
    *,
    model: str,
    voice: str,
    instructions: str,
    transcription_model: str,
    tools: list[dict[str, Any]],
) -> dict[str, Any]:
    """Construct the OpenAI Realtime session JSON sent alongside the SDP offer."""
    return {
        "type": "realtime",
        "model": model,
        "output_modalities": ["audio"],
        "instructions": instructions,
        "audio": {
            "input": {
                "transcription": {"model": transcription_model},
                "turn_detection": {
                    "type": "server_vad",
                    "create_response": True,
                },
            },
            "output": {
                "voice": openai_wire_voice(voice),
            },
        },
        "tools": tools,
        "tool_choice": "auto",
    }


async def hangup_openai_realtime_call(
    *,
    base_url: str,
    api_key: str,
    call_id: str,
    http_client_factory: HttpClientFactory,
) -> None:
    """Best-effort hangup on OpenAI Realtime so aborted or closed calls stop billing."""
    try:
        url = f"{base_url.rstrip('/')}/v1/realtime/calls/{quote(call_id, safe='')}/hangup"
        verify = build_tls_ssl_context(url)
        timeout = httpx.Timeout(connect=3.0, read=3.0, write=3.0, pool=3.0)
        client = http_client_factory(timeout, verify)
        try:
            await client.post(url, headers={"Authorization": f"Bearer {api_key}"})
        finally:
            await client.aclose()
    except Exception:  # noqa: BLE001 - teardown must stay non-fatal
        _logger.debug("Best-effort Realtime call hangup skipped for call_id=%s", call_id)


async def negotiate_openai_realtime_call(
    *,
    base_url: str,
    api_key: str,
    sdp_offer: str,
    session_config: Mapping[str, Any],
    timeout_s: float,
    http_client_factory: HttpClientFactory,
) -> tuple[str, str]:
    """Relay a WebRTC SDP offer to ``POST /v1/realtime/calls`` and return ``(call_id, sdp)``."""
    url = f"{base_url.rstrip('/')}/v1/realtime/calls"
    verify = build_tls_ssl_context(url)
    timeout = httpx.Timeout(connect=timeout_s, read=20.0, write=15.0, pool=10.0)
    client = http_client_factory(timeout, verify)
    try:
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            files={
                "sdp": (None, sdp_offer, "application/sdp"),
                "session": (None, json.dumps(session_config), "application/json"),
            },
        )
    except httpx.TimeoutException:
        raise VoiceProviderError(
            "timeout", "Timed out negotiating OpenAI live WebRTC session."
        ) from None
    except Exception:  # noqa: BLE001 - wrap transport errors without chaining auth headers
        raise VoiceProviderError(
            "connection_failed", "Could not reach OpenAI live WebRTC endpoint."
        ) from None
    finally:
        await client.aclose()

    if not response.is_success:
        vendor_code: str | None = None
        vendor_type: str | None = None
        with contextlib.suppress(Exception):
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                raw_code = body["error"].get("code")
                raw_type = body["error"].get("type")
                vendor_code = str(raw_code) if raw_code is not None else ""
                vendor_type = str(raw_type) if raw_type is not None else ""
        code, message = classify_provider_error(
            provider="openai",
            status_code=response.status_code,
            vendor_code=vendor_code,
            vendor_type=vendor_type,
        )
        raise VoiceProviderError(code, message)

    sdp_answer = response.text
    call_id = extract_call_id(response)
    if not call_id or not sdp_answer.startswith(("v=0\r\n", "v=0\n")):
        if call_id:
            await hangup_openai_realtime_call(
                base_url=base_url,
                api_key=api_key,
                call_id=call_id,
                http_client_factory=http_client_factory,
            )
        raise VoiceProviderError("provider_error", "Invalid Realtime call location or SDP answer.")
    return call_id, sdp_answer


async def connect_openai_sideband(
    *,
    base_url: str,
    api_key: str,
    call_id: str,
    ws_connector: WsConnector,
    open_timeout: float = 10.0,
) -> Any:
    """Open the server-side OpenAI Realtime sideband WebSocket for *call_id*."""
    ws_base = to_websocket_base_url(base_url)
    ws_url = f"{ws_base}/v1/realtime?{urlencode({'call_id': call_id})}"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        return await ws_connector(ws_url, headers, open_timeout)
    except Exception:  # noqa: BLE001 - wrap WS connect errors without chaining auth headers
        raise VoiceProviderError(
            "connection_failed", "Realtime sideband could not attach."
        ) from None


def parse_sideband_event(raw: Any) -> dict[str, Any] | None:
    """Parse one raw sideband WebSocket frame into a JSON object, ignoring malformed frames."""
    if not isinstance(raw, str):
        return None
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


_LIFECYCLE_LOG_EVENTS = frozenset(
    {
        "session.created",
        "session.updated",
        "input_audio_buffer.speech_started",
        "input_audio_buffer.speech_stopped",
        "response.done",
    }
)


def normalize_openai_sideband_event(
    event: Mapping[str, Any],
    *,
    max_transcript_chars: int,
) -> dict[str, Any] | None:
    """Normalize one OpenAI Realtime sideband event into a transport-neutral action dict."""
    etype = str(event.get("type", ""))

    if etype == "error":
        err = event.get("error") if isinstance(event.get("error"), Mapping) else {}
        vendor_code = str(err.get("code") or "")
        vendor_type = str(err.get("type") or "")
        if vendor_code == "response_cancel_not_active":
            return {"kind": "benign_cancel"}
        _, safe_msg = classify_provider_error(
            provider="openai",
            status_code=None,
            vendor_code=vendor_code or None,
            vendor_type=vendor_type or None,
        )
        return {
            "kind": "error",
            "vendor_code": vendor_code or "unknown",
            "vendor_type": vendor_type or "unknown",
            "message": safe_msg,
        }

    if etype in _LIFECYCLE_LOG_EVENTS:
        status = None
        if etype == "response.done" and isinstance(event.get("response"), Mapping):
            status = event["response"].get("status")
        return {"kind": "lifecycle_log", "event_type": etype, "status": status}

    if etype == "conversation.item.input_audio_transcription.delta":
        delta = str(event.get("delta") or "")
        if not delta:
            return None
        return {
            "kind": "transcript_delta",
            "role": "user",
            "item_id": str(event.get("item_id") or "user"),
            "delta": delta,
        }

    if etype == "conversation.item.input_audio_transcription.completed":
        text = str(event.get("transcript") or "").strip()[:max_transcript_chars]
        raw_id = event.get("item_id")
        return {
            "kind": "transcript_final",
            "role": "user",
            "item_id": str(raw_id) if raw_id else None,
            "text": text,
        }

    if etype == "response.output_audio_transcript.delta":
        delta = str(event.get("delta") or "")
        if not delta:
            return None
        return {
            "kind": "transcript_delta",
            "role": "assistant",
            "item_id": str(event.get("item_id") or "assistant"),
            "delta": delta,
        }

    if etype == "response.output_audio_transcript.done":
        text = str(event.get("transcript") or "").strip()[:max_transcript_chars]
        raw_id = event.get("item_id")
        return {
            "kind": "transcript_final",
            "role": "assistant",
            "item_id": str(raw_id) if raw_id else None,
            "text": text,
        }

    if etype == "response.output_item.done":
        item = event.get("item")
        if (
            isinstance(item, Mapping)
            and item.get("type") == "function_call"
            and item.get("status") == "completed"
        ):
            call_id = str(item.get("call_id") or "")
            if not call_id or len(call_id) > 128:
                return None
            return {
                "kind": "function_call",
                "call_id": call_id,
                "name": str(item.get("name") or ""),
                "raw_args": str(item.get("arguments") or "{}"),
            }

    return None


async def send_sideband_tool_result(
    ws: Any,
    *,
    call_id: str,
    result: Mapping[str, Any],
    timeout_s: float = SIDEBAND_SEND_TIMEOUT_S,
) -> None:
    """Send a bounded ``function_call_output`` + ``response.create`` pair over the sideband."""
    try:
        async with asyncio.timeout(timeout_s):
            await ws.send(
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(result),
                        },
                    }
                )
            )
            await ws.send(json.dumps({"type": "response.create"}))
    except TimeoutError:
        _logger.warning("Timed out sending Realtime sideband tool output for call_id=%s", call_id)
    except Exception:  # noqa: BLE001 - sideband send failure must not crash tool execution
        _logger.debug("Skipped Realtime sideband tool output send for call_id=%s", call_id)


async def send_sideband_system_notice(
    ws: Any,
    *,
    notice: str,
    timeout_s: float = SIDEBAND_SEND_TIMEOUT_S,
) -> None:
    """Send a bounded system notice item over the sideband WebSocket."""
    try:
        async with asyncio.timeout(timeout_s):
            await ws.send(
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": notice}],
                        },
                    }
                )
            )
    except TimeoutError:
        _logger.warning("Timed out sending Realtime sideband confirmation notice")
    except Exception:  # noqa: BLE001 - confirmation dispatch already succeeded
        _logger.debug("Skipped Realtime sideband confirmation notice send")


async def send_sideband_session_instructions(
    ws: Any,
    *,
    instructions: str,
    send_timeout_s: float = SIDEBAND_SEND_TIMEOUT_S,
) -> None:
    """Push updated Realtime session instructions over the active sideband WebSocket."""
    try:
        async with asyncio.timeout(send_timeout_s):
            await ws.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": {
                            "type": "realtime",
                            "instructions": instructions,
                        },
                    }
                )
            )
    except TimeoutError:
        _logger.warning("Timed out sending Realtime sideband session.update instructions")
    except Exception:  # noqa: BLE001 - best-effort update must not fail mode toggle
        _logger.debug("Skipped Realtime sideband session.update instructions send")
