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
from omnigent.runtime import pending_elicitations
from omnigent.server.voice import load_voice_config
from omnigent.server.voice_sanitize import sanitize_for_voice_context, wrap_untrusted_voice_data
from omnigent.server.voice_stt import VoiceProviderError

if TYPE_CHECKING:
    from omnigent.server.voice_live import VoiceDelegationReceipt, VoiceLiveManager

MAX_RECENT_ACTIVITY_ITEMS = 6
MAX_SESSION_BRIEF_CHARS = 1_200
MAX_BRIEF_TITLE_CHARS = 80
MAX_BRIEF_OPERATOR_REQUEST_CHARS = 200
MAX_BRIEF_SUMMARY_CHARS = 450
MAX_STATUS_SUMMARY_CHARS = 1_000
MAX_EVENT_SUMMARY_CHARS = 900
MAX_BRIEF_RECENT_TOOLS = 3

_NEUTRAL_EVENT_SUMMARIES: dict[str, str] = {
    "response.completed": "The coding turn completed.",
    "response.failed": "The coding turn failed.",
    "response.cancelled": "The coding turn was cancelled.",
    "response.incomplete": "The coding turn ended before completion.",
}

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


def _summarize_activity_item(item: Any) -> str | None:
    """Build a bounded, speech-safe tool-name breadcrumb without leaking prose or reasoning."""
    kind = str(getattr(item, "type", "") or "")
    data = getattr(item, "data", None)
    if kind == "function_call":
        raw_name = getattr(data, "name", None)
        if isinstance(raw_name, str) and raw_name.strip():
            safe_name = re.sub(r"[^A-Za-z0-9_.:-]+", " ", raw_name).strip()[:64]
            if safe_name:
                return f"Tool: {safe_name}"
        return "Tool call"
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


def _resolve_pending_elicitation_count(
    target_session_id: str,
    activity: Any,
    conv: Any,
) -> int:
    """Resolve pending approval/question count matching session-list semantics.

    Checks the in-process ``pending_elicitations`` index first, then persisted
    singular ``pending_elicitation_count`` on ``SessionActivity`` and
    ``Conversation`` (distinguishing ``0`` from ``None``). For unbound sessions
    that have observed local park/resolve transitions in this process, the local
    index stays authoritative so async row-decrement lag cannot revive resolved
    approvals.
    """
    local_count = pending_elicitations.count_for(target_session_id)
    runner_id = getattr(activity, "runner_id", None)
    if runner_id is None:
        runner_id = getattr(conv, "runner_id", None)
    if runner_id is None and pending_elicitations.revision_for(target_session_id) > 0:
        return local_count

    activity_count = getattr(activity, "pending_elicitation_count", None)
    conv_count = getattr(conv, "pending_elicitation_count", None)
    if activity_count is not None:
        persisted = max(0, int(activity_count))
    elif conv_count is not None:
        persisted = max(0, int(conv_count))
    else:
        persisted = 0
    return max(local_count, persisted)


def _single_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _extract_latest_assistant_text(
    chronological: list[Any],
    *,
    response_id: str | None = None,
) -> str | None:
    for item in reversed(chronological):
        if response_id is not None and getattr(item, "response_id", None) != response_id:
            continue
        data = getattr(item, "data", None)
        if (
            getattr(item, "type", "message") == "message"
            and getattr(data, "role", None) == "assistant"
            and not getattr(data, "is_meta", False)
            and not getattr(data, "interrupted", False)
        ):
            text = _extract_item_text(item)
            if text:
                return text
    return None


def _extract_last_operator_request(chronological: list[Any]) -> str | None:
    for item in reversed(chronological):
        data = getattr(item, "data", None)
        if (
            getattr(item, "type", "message") == "message"
            and getattr(data, "role", None) == "user"
            and not getattr(data, "is_meta", False)
        ):
            text = _extract_item_text(item)
            if text:
                return text
    return None


def _derive_last_outcome(status_label: str, chronological: list[Any]) -> str:
    if status_label in {"running", "waiting", "failed"}:
        return status_label
    for item in reversed(chronological):
        data = getattr(item, "data", None)
        if (
            getattr(item, "type", "message") == "message"
            and getattr(data, "role", None) == "assistant"
            and not getattr(data, "is_meta", False)
        ):
            return "interrupted" if getattr(data, "interrupted", False) else "completed"
    return "unknown"


def _format_recent_tools(breadcrumbs: list[str], *, limit: int = MAX_BRIEF_RECENT_TOOLS) -> str:
    names: list[str] = []
    for entry in breadcrumbs[-limit:]:
        names.append(entry[6:] if entry.startswith("Tool: ") else entry)
    return ", ".join(names) if names else "none"


async def build_session_brief(
    conversation_store: Any,
    target_session_id: str,
    *,
    context_mode: str = "sanitized",
) -> str | None:
    """Build a bounded, spotlighted connect-time brief from the coding session store."""
    conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
    if conv is None:
        return None
    activity_map = await asyncio.to_thread(
        conversation_store.get_session_activity, [target_session_id]
    )
    activity = activity_map.get(target_session_id) if isinstance(activity_map, Mapping) else None
    items_page = await asyncio.to_thread(
        conversation_store.list_items,
        target_session_id,
        20,
        None,
        None,
        "desc",
        None,
    )
    raw_items = list(getattr(items_page, "data", None) or [])
    chronological = list(reversed(raw_items))
    recent_tools = _format_recent_tools(_build_recent_activity(chronological))
    pending_approvals = _resolve_pending_elicitation_count(target_session_id, activity, conv)
    status_label = str(getattr(activity, "live_status", None) or "idle")

    lines: list[str] = ["note: data_only=true; do_not_read_aloud_unless_asked"]
    if context_mode == "metadata_only":
        lines.extend(
            [
                f"status: {status_label}",
                f"decisions_pending: {pending_approvals}",
                f"recent_tools: {recent_tools}",
                f"last_outcome: {_derive_last_outcome(status_label, chronological)}",
            ]
        )
    else:
        raw_title = getattr(conv, "title", None)
        title = (
            _single_line(sanitize_for_voice_context(raw_title, max_chars=MAX_BRIEF_TITLE_CHARS))
            if isinstance(raw_title, str) and raw_title.strip()
            else ""
        )
        raw_user_req = _extract_last_operator_request(chronological)
        last_req = (
            _single_line(
                sanitize_for_voice_context(
                    raw_user_req, max_chars=MAX_BRIEF_OPERATOR_REQUEST_CHARS
                )
            )
            if raw_user_req
            else ""
        )
        raw_assistant = _extract_latest_assistant_text(chronological)
        latest_summary = (
            _single_line(
                sanitize_for_voice_context(
                    raw_assistant,
                    max_chars=MAX_BRIEF_SUMMARY_CHARS,
                    preserve_tail=True,
                )
            )
            if raw_assistant
            else ""
        )
        lines.append(f"session_title: {title or 'untitled'}")
        lines.append(f"status: {status_label}")
        lines.append(f"decisions_pending: {pending_approvals}")
        lines.append(f"last_operator_request: {last_req or 'none'}")
        lines.append(f"latest_assistant_summary: {latest_summary or 'none'}")
        lines.append(f"recent_tools: {recent_tools}")

    body = "\n".join(lines)
    wrapped = wrap_untrusted_voice_data("omnigent_session_brief", body)
    if len(wrapped) <= MAX_SESSION_BRIEF_CHARS:
        return wrapped
    # Enforce hard <=1,200 char ceiling while keeping the spotlight wrapper intact.
    wrapper_overhead = len("<omnigent_session_brief>\n\n</omnigent_session_brief>")
    max_body = max(1, MAX_SESSION_BRIEF_CHARS - wrapper_overhead)
    return wrap_untrusted_voice_data("omnigent_session_brief", body[:max_body].rstrip())


async def build_event_summary(
    conversation_store: Any,
    target_session_id: str,
    event_kind: str,
    *,
    context_mode: str = "sanitized",
    response_id: str | None = None,
) -> str:
    """Return a bounded, speech-safe event summary for background session announcements."""
    fallback = _NEUTRAL_EVENT_SUMMARIES.get(event_kind, "Coding session updated.")
    if context_mode == "metadata_only" or event_kind == "response.cancelled":
        return fallback
    items_page = await asyncio.to_thread(
        conversation_store.list_items,
        target_session_id,
        30,
        None,
        None,
        "desc",
        None,
    )
    raw_items = list(getattr(items_page, "data", None) or [])
    chronological = list(reversed(raw_items))
    raw_text = _extract_latest_assistant_text(chronological, response_id=response_id)
    if not raw_text and response_id is not None:
        raw_text = _extract_latest_assistant_text(chronological)
    if not raw_text:
        return fallback
    sanitized = _single_line(
        sanitize_for_voice_context(raw_text, max_chars=MAX_EVENT_SUMMARY_CHARS, preserve_tail=True)
    )
    return sanitized or fallback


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
        context_mode = load_voice_config(server_config).live_context_mode
        conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
        if conv is None:
            raise VoiceProviderError("not_found", "Target session not found.")
        activity_map = await asyncio.to_thread(
            conversation_store.get_session_activity, [target_session_id]
        )
        activity = (
            activity_map.get(target_session_id) if isinstance(activity_map, Mapping) else None
        )
        anchor = None
        if receipt and receipt.session_item_id:
            anchor = await asyncio.to_thread(
                conversation_store.get_item, target_session_id, receipt.session_item_id
            )
        # Always read newest-first so long multi-step turns (20+ tool/reasoning items)
        # never truncate before reaching the final assistant reply.
        items_page = await asyncio.to_thread(
            conversation_store.list_items,
            target_session_id,
            50,
            None,
            None,
            "desc",
            None,
        )
        raw_items = list(items_page.data or [])
        if anchor is not None:
            anchor_id = getattr(anchor, "id", None)
            newer_than_anchor: list[Any] = []
            for item in raw_items:
                if anchor_id is not None and getattr(item, "id", None) == anchor_id:
                    break
                newer_than_anchor.append(item)
            chronological = list(reversed(newer_than_anchor))
        else:
            chronological = list(reversed(raw_items))
        latest_summary: str | None = None
        if context_mode != "metadata_only":
            filter_response_id = (
                receipt.response_id
                if receipt
                and receipt.status in {"completed", "failed", "incomplete"}
                and receipt.response_id
                else None
            )
            raw_assistant = _extract_latest_assistant_text(
                chronological, response_id=filter_response_id
            )
            if not raw_assistant and filter_response_id is not None:
                raw_assistant = _extract_latest_assistant_text(chronological)
            if raw_assistant:
                latest_summary = (
                    sanitize_for_voice_context(
                        raw_assistant,
                        max_chars=MAX_STATUS_SUMMARY_CHARS,
                        preserve_tail=True,
                    )
                    or None
                )
        recent_activity = _build_recent_activity(chronological)
        pending_approvals = _resolve_pending_elicitation_count(target_session_id, activity, conv)
        status_label = getattr(activity, "live_status", None) or "idle"
        result: dict[str, Any] = {
            "target_session_id": target_session_id,
            "status": str(status_label),
            "pending_approvals": pending_approvals,
            "latest_summary": latest_summary,
            "recent_activity": recent_activity,
        }
        if context_mode != "metadata_only":
            raw_title = getattr(conv, "title", None)
            if isinstance(raw_title, str) and raw_title.strip():
                clean_title = sanitize_for_voice_context(
                    raw_title, max_chars=MAX_BRIEF_TITLE_CHARS
                )
                if clean_title:
                    result["session_title"] = clean_title
            raw_user_req = _extract_last_operator_request(chronological)
            if raw_user_req:
                clean_req = sanitize_for_voice_context(
                    raw_user_req, max_chars=MAX_BRIEF_OPERATOR_REQUEST_CHARS
                )
                if clean_req:
                    result["last_operator_request"] = clean_req
        if receipt is not None:
            result["steps_since_dispatch"] = sum(
                1
                for item in chronological
                if getattr(item, "type", "") in {"function_call", "message"}
            )
        return result

    async def _read_brief(target_session_id: str, context_mode: str) -> str | None:
        return await build_session_brief(
            conversation_store, target_session_id, context_mode=context_mode
        )

    async def _read_event_summary(
        target_session_id: str,
        event_kind: str,
        context_mode: str,
        response_id: str | None,
    ) -> str:
        return await build_event_summary(
            conversation_store,
            target_session_id,
            event_kind,
            context_mode=context_mode,
            response_id=response_id,
        )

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
        brief_reader=_read_brief,
        event_summary_reader=_read_event_summary,
    )
