"""Omnigent session-store and ASGI dispatch delegate for Live Voice sessions.

Wires :class:`omnigent.server.voice_live.VoiceLiveManager` onto Omnigent's
conversation store, permission checks, and internal session events route.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.voice import sanitize_text_for_speech
from omnigent.server.voice_stt import VoiceProviderError

if TYPE_CHECKING:
    from omnigent.server.voice_live import VoiceDelegationReceipt, VoiceLiveManager

MAX_RECENT_ACTIVITY_ITEMS = 6

_FORWARDED_AUTH_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "x-forwarded-email",
        "x-forwarded-user",
        "x-forwarded-preferred-username",
    }
)
_AGENT_ORIGIN_HEADERS = frozenset(
    {
        ORCHESTRATION_SOURCE_HEADER.lower(),
        RUNNER_TUNNEL_TOKEN_HEADER.lower(),
    }
)


def extract_auth_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Capture only human identity headers needed to replay an authorized turn via ASGI.

    Live Voice routes are a human-UI surface and reject agent-originated calls
    at the route boundary via :func:`is_agent_connection`. As defense-in-depth,
    this helper also refuses requests carrying runner/agent origin headers so
    agent-scoped headers can never be stripped to escalate privileges on inner
    ASGI dispatch.
    """
    if any(k.lower() in _AGENT_ORIGIN_HEADERS for k in headers):
        raise VoiceProviderError(
            "forbidden", "Live voice delegation is not available to agent connections."
        )
    allowed = set(_FORWARDED_AUTH_HEADERS)
    custom_header = os.environ.get("OMNIGENT_AUTH_HEADER", "").strip().lower()
    if custom_header:
        allowed.add(custom_header)
    return {k: v for k, v in headers.items() if k.lower() in allowed and isinstance(v, str) and v}


def _extract_item_text(item: Any) -> str:
    data = getattr(item, "data", None)
    content = getattr(data, "content", None)
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
            elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]).strip())
        return "\n".join(p for p in parts if p)
    return ""


def _extract_reasoning_text(item: Any) -> str:
    data = getattr(item, "data", None)
    summary = getattr(data, "summary", None)
    if isinstance(summary, list):
        parts: list[str] = []
        for entry in summary:
            text = getattr(entry, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
            elif isinstance(entry, Mapping) and isinstance(entry.get("text"), str):
                parts.append(str(entry["text"]).strip())
        if parts:
            return " ".join(parts)
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    return _extract_item_text(item)


def _summarize_activity_item(item: Any) -> str | None:
    """Build a bounded, speech-safe progress breadcrumb without leaking raw tool args/outputs."""
    kind = str(getattr(item, "type", "") or "")
    data = getattr(item, "data", None)
    if kind == "function_call":
        raw_name = getattr(data, "name", None)
        if isinstance(raw_name, str) and raw_name.strip():
            safe_name = re.sub(r"[^A-Za-z0-9_.:-]+", " ", raw_name).strip()[:64]
            if safe_name:
                return f"Tool: {safe_name}"
        return "Tool call"
    if kind == "reasoning":
        text = sanitize_text_for_speech(_extract_reasoning_text(item))
        if text:
            return f"Thinking: {text[:140]}"
        return None
    if (
        kind == "message"
        and getattr(data, "role", None) == "assistant"
        and not getattr(data, "is_meta", False)
        and not getattr(data, "interrupted", False)
    ):
        text = sanitize_text_for_speech(_extract_item_text(item))
        if text:
            return f"Note: {text[:160]}"
    return None


def _build_recent_activity(items: list[Any]) -> list[str]:
    """Collapse consecutive identical tool names into compact speech-safe breadcrumbs."""
    breadcrumbs: list[str] = []
    last_label: str | None = None
    repeat_count = 0
    for item in items:
        label = _summarize_activity_item(item)
        if not label:
            continue
        if label == last_label and label.startswith("Tool: "):
            repeat_count += 1
            breadcrumbs[-1] = f"{label} (×{repeat_count})"
        else:
            last_label = label
            repeat_count = 1
            breadcrumbs.append(label)
    return breadcrumbs[-MAX_RECENT_ACTIVITY_ITEMS:]


def build_app_voice_live_manager(
    *,
    app: Any,
    server_config: Mapping[str, Any] | None,
    conversation_store: Any,
    permission_store: Any,
) -> VoiceLiveManager:
    """Wire :class:`VoiceLiveManager` onto Omnigent's real stores and session event route."""
    from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
    from omnigent.server.routes._auth_helpers import require_access
    from omnigent.server.voice_live import VoiceLiveManager
    from omnigent.server.ws_origin import OMNIGENT_INTERNAL_WS_ORIGIN

    async def _auth_check(actor_user_id: str | None, target_session_id: str, level: str) -> None:
        if not target_session_id or target_session_id.startswith("temp:"):
            raise VoiceProviderError("not_found", "Target session not found.")
        required = LEVEL_EDIT if level == "edit" else LEVEL_READ
        try:
            await require_access(
                actor_user_id,
                target_session_id,
                required,
                permission_store,
                conversation_store,
            )
        except OmnigentError as exc:
            if exc.code == ErrorCode.FORBIDDEN:
                raise VoiceProviderError(
                    "forbidden", "Not authorized for the target coding session."
                ) from exc
            raise VoiceProviderError("not_found", "Target session not found.") from exc
        if permission_store is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
            if conv is None:
                raise VoiceProviderError("not_found", "Target session not found.")

    async def _read_status(
        target_session_id: str, receipt: VoiceDelegationReceipt | None
    ) -> dict[str, Any]:
        conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
        if conv is None:
            raise VoiceProviderError("not_found", "Target session not found.")
        activity_map = await asyncio.to_thread(
            conversation_store.get_session_activity, [target_session_id]
        )
        activity = activity_map.get(target_session_id)
        anchor = None
        if receipt and receipt.session_item_id:
            anchor = await asyncio.to_thread(
                conversation_store.get_item, target_session_id, receipt.session_item_id
            )
        items_page = await asyncio.to_thread(
            conversation_store.list_items,
            target_session_id,
            20,
            anchor.id if anchor else None,
            None,
            "asc" if anchor else "desc",
            None,
        )
        raw_items = list(items_page.data or [])
        chronological = raw_items if anchor else list(reversed(raw_items))
        latest_summary: str | None = None
        for item in reversed(chronological):
            if (
                receipt
                and receipt.status in {"completed", "failed", "incomplete"}
                and receipt.response_id
                and getattr(item, "response_id", None) != receipt.response_id
            ):
                continue
            if (
                getattr(item, "type", "message") == "message"
                and getattr(item.data, "role", None) == "assistant"
                and not getattr(item.data, "is_meta", False)
                and not getattr(item.data, "interrupted", False)
            ):
                text = _extract_item_text(item)
                if text:
                    latest_summary = sanitize_text_for_speech(text)[:500]
                    break
        recent_activity = _build_recent_activity(chronological)
        pending_approvals = int(
            getattr(activity, "pending_elicitations_count", None)
            or getattr(conv, "pending_elicitations_count", None)
            or 0
        )
        status_label = getattr(activity, "live_status", None) or "idle"
        result: dict[str, Any] = {
            "target_session_id": target_session_id,
            "status": str(status_label),
            "pending_approvals": pending_approvals,
            "latest_summary": latest_summary,
            "recent_activity": recent_activity,
        }
        if receipt is not None:
            result["steps_since_dispatch"] = sum(
                1
                for item in chronological
                if getattr(item, "type", "") in {"function_call", "message"}
            )
        return result

    async def _dispatch_turn(
        _actor_user_id: str | None,
        target_session_id: str,
        instruction: str,
        stable_id: str,
        auth_headers: Mapping[str, str],
    ) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
            **dict(auth_headers),
        }
        payload = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": instruction}],
                "stable_id": stable_id,
            },
        }
        encoded_session = quote(target_session_id, safe="")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://omnigent.local", timeout=20.0
        ) as client:
            resp = await client.post(
                f"/v1/sessions/{encoded_session}/events",
                headers=headers,
                json=payload,
            )
        if resp.status_code >= 400:
            detail = "Session rejected the delegated turn."
            with contextlib.suppress(Exception):
                body = resp.json()
                if isinstance(body, dict):
                    if isinstance(body.get("reason"), str):
                        detail = body["reason"]
                    elif isinstance(body.get("detail"), str):
                        detail = body["detail"]
                    elif isinstance(body.get("error"), dict) and isinstance(
                        body["error"].get("message"), str
                    ):
                        detail = body["error"]["message"]
            return {
                "denied": True,
                "status_code": resp.status_code,
                "reason": detail,
                "message": detail,
            }
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {"queued": True}

    return VoiceLiveManager(
        server_config=server_config,
        auth_check=_auth_check,
        read_status=_read_status,
        dispatch_turn=_dispatch_turn,
    )
