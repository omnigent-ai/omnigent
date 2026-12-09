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
MAX_RECENT_TURNS_LIMIT = 10
DEFAULT_RECENT_TURNS_LIMIT = 5
MAX_RECENT_TURNS_SCAN = 60
MAX_TURN_HISTORY_ITEM_CHARS = 600
MAX_FULL_LATEST_CHARS = 3_000
MAX_RECENT_TURNS_TOTAL_CHARS = 6_000
MAX_CONTEXT_PRS = 8
MAX_CONTEXT_CHILDREN = 8
MAX_CONTEXT_JOURNAL_ENTRIES = 6
MAX_CONTEXT_FIELD_CHARS = 160
MAX_PENDING_APPROVAL_DETAILS = 6
MAX_APPROVAL_PROMPT_CHARS = 260
_UNSAFE_IDENTIFIER_RE = re.compile(r"[\x00-\x1f\x7f<>]+")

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


def _sanitize_context_field(
    value: object,
    *,
    max_chars: int = MAX_CONTEXT_FIELD_CHARS,
    preserve_tail: bool = False,
) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = _single_line(
        sanitize_for_voice_context(value, max_chars=max_chars, preserve_tail=preserve_tail)
    )
    return cleaned or None


def _sanitize_identifier(value: object, *, max_chars: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _UNSAFE_IDENTIFIER_RE.sub("", value).strip()
    if not cleaned:
        return None
    return cleaned[:max_chars]


def _shorten_workspace(value: object, *, max_chars: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    raw = _UNSAFE_IDENTIFIER_RE.sub("", value).strip().rstrip("/\\")
    if not raw:
        return None
    parts = [p for p in re.split(r"[\\/]+", raw) if p]
    short = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else raw)
    return _sanitize_context_field(short, max_chars=max_chars)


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
    git_branch = _sanitize_identifier(getattr(conv, "git_branch", None), max_chars=80)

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
        if git_branch:
            lines.append(f"git_branch: {git_branch}")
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
        task_summary = _sanitize_context_field(getattr(conv, "task_summary", None), max_chars=120)
        blocked_on = _sanitize_context_field(getattr(conv, "blocked_on", None), max_chars=120)
        lines.append(f"session_title: {title or 'untitled'}")
        lines.append(f"status: {status_label}")
        if git_branch:
            lines.append(f"git_branch: {git_branch}")
        if task_summary:
            lines.append(f"task_summary: {task_summary}")
        if blocked_on:
            lines.append(f"blocked_on: {blocked_on}")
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


async def _require_target_conversation(
    conversation_store: Any, target_session_id: str
) -> tuple[Any, Any]:
    conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
    if conv is None:
        raise VoiceProviderError("not_found", "Target session not found.")
    activity_map = await asyncio.to_thread(
        conversation_store.get_session_activity, [target_session_id]
    )
    activity = activity_map.get(target_session_id) if isinstance(activity_map, Mapping) else None
    return conv, activity


def _summarize_journal_entry_content(content: object) -> str | None:
    if not isinstance(content, Mapping):
        return None
    for key in ("text", "summary", "reason", "status", "name"):
        cleaned = _sanitize_context_field(content.get(key), max_chars=MAX_CONTEXT_FIELD_CHARS)
        if cleaned:
            return cleaned
    return None


def _project_plan_summary(plan_entry: Any) -> dict[str, Any] | None:
    content = getattr(plan_entry, "content", None)
    if not isinstance(content, Mapping):
        return None
    name = _sanitize_context_field(content.get("name"), max_chars=80)
    steps_raw = content.get("steps")
    step_labels: list[str] = []
    if isinstance(steps_raw, list):
        for step in steps_raw[:8]:
            if isinstance(step, Mapping):
                label = _sanitize_context_field(
                    step.get("title") or step.get("name") or step.get("id"),
                    max_chars=48,
                )
                if label:
                    step_labels.append(label)
            elif isinstance(step, str):
                label = _sanitize_context_field(step, max_chars=48)
                if label:
                    step_labels.append(label)
    if not name and not step_labels:
        return None
    summary: dict[str, Any] = {}
    if name:
        summary["name"] = name
    if step_labels:
        summary["steps"] = step_labels
    return summary


async def _read_linked_prs_context(
    conversation_store: Any, target_session_id: str, *, include_title: bool
) -> list[dict[str, Any]]:
    try:
        from omnigent.server import session_pull_requests

        pr_store = session_pull_requests.open_store(conversation_store)
        if pr_store is None:
            return []
        stored = await asyncio.to_thread(pr_store.read, target_session_id)
    except Exception:  # noqa: BLE001 - optional store may be unavailable in tests/fixtures
        return []
    entries = getattr(stored, "entries", None) if stored is not None else None
    if not entries:
        return []
    projected: list[dict[str, Any]] = []
    for entry in entries[:MAX_CONTEXT_PRS]:
        repo = _sanitize_identifier(getattr(entry, "repository", None), max_chars=80)
        number = getattr(entry, "number", None)
        state = _sanitize_identifier(getattr(entry, "state", None), max_chars=32)
        relationship = _sanitize_identifier(getattr(entry, "relationship", None), max_chars=32)
        row: dict[str, Any] = {
            "repository": repo,
            "number": number,
            "state": state,
            "is_draft": getattr(entry, "is_draft", None),
            "relationship": relationship,
        }
        if include_title:
            title = _sanitize_context_field(getattr(entry, "title", None), max_chars=100)
            if title:
                row["title"] = title
        projected.append(row)
    return projected


async def _read_child_sessions_context(
    conversation_store: Any, target_session_id: str, *, include_prose: bool
) -> list[dict[str, Any]]:
    list_fn = getattr(conversation_store, "list_conversations", None)
    if not callable(list_fn):
        return []
    try:
        page = await asyncio.to_thread(
            list_fn,
            limit=MAX_CONTEXT_CHILDREN,
            kind="sub_agent",
            parent_conversation_id=target_session_id,
            order="desc",
            sort_by="updated_at",
        )
    except Exception:  # noqa: BLE001 - tolerate mock stores with narrower signatures
        return []
    children = list(getattr(page, "data", None) or [])
    if not children:
        return []
    activity_map: Mapping[str, Any] = {}
    with contextlib.suppress(Exception):
        loaded = await asyncio.to_thread(
            conversation_store.get_session_activity, [c.id for c in children]
        )
        if isinstance(loaded, Mapping):
            activity_map = loaded
    projected: list[dict[str, Any]] = []
    for child in children[:MAX_CONTEXT_CHILDREN]:
        child_activity = activity_map.get(child.id)
        status_label = str(getattr(child_activity, "live_status", None) or "idle")
        row: dict[str, Any] = {
            "sub_agent_name": _sanitize_identifier(getattr(child, "sub_agent_name", None))
            or "sub_agent",
            "status": status_label,
            "pending_approvals": _resolve_pending_elicitation_count(
                child.id, child_activity, child
            ),
        }
        if include_prose:
            title = _sanitize_context_field(getattr(child, "title", None), max_chars=80)
            if title:
                row["title"] = title
            task_summary = _sanitize_context_field(
                getattr(child, "task_summary", None), max_chars=120
            )
            if task_summary:
                row["task_summary"] = task_summary
            blocked_on = _sanitize_context_field(getattr(child, "blocked_on", None), max_chars=100)
            if blocked_on:
                row["blocked_on"] = blocked_on
        projected.append(row)
    return projected


async def _read_journal_context(
    conversation_store: Any, target_session_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        from omnigent.server import session_journal

        journal_store = session_journal.open_store(conversation_store)
        if journal_store is None:
            return None, []
        plan_entry = await asyncio.to_thread(journal_store.current_plan, target_session_id)
        page = await asyncio.to_thread(
            journal_store.list_entries,
            target_session_id,
            limit=MAX_CONTEXT_JOURNAL_ENTRIES,
            order="desc",
        )
    except Exception:  # noqa: BLE001 - optional store may be unavailable in tests/fixtures
        return None, []
    plan_summary = _project_plan_summary(plan_entry) if plan_entry is not None else None
    raw_entries = list(getattr(page, "entries", None) or [])
    highlights: list[dict[str, Any]] = []
    for entry in reversed(raw_entries):
        summary = _summarize_journal_entry_content(getattr(entry, "content", None))
        if not summary:
            continue
        item: dict[str, Any] = {
            "kind": _sanitize_identifier(getattr(entry, "kind", None), max_chars=32) or "note",
            "summary": summary,
        }
        step = _sanitize_identifier(getattr(entry, "step", None), max_chars=48)
        if step:
            item["step"] = step
        highlights.append(item)
    return plan_summary, highlights


async def read_recent_turns(
    conversation_store: Any,
    target_session_id: str,
    *,
    limit: int = DEFAULT_RECENT_TURNS_LIMIT,
    full_latest: bool = False,
    context_mode: str = "sanitized",
) -> dict[str, Any]:
    """Read bounded, speech-safe recent operator/assistant turns from the session store."""
    await _require_target_conversation(conversation_store, target_session_id)
    clamped_limit = max(1, min(int(limit), MAX_RECENT_TURNS_LIMIT))
    if context_mode == "metadata_only":
        return {
            "target_session_id": target_session_id,
            "context_mode": "metadata_only",
            "count": 0,
            "turns": [],
            "note": "Conversation transcript text is restricted by server policy.",
        }
    items_page = await asyncio.to_thread(
        conversation_store.list_items,
        target_session_id,
        MAX_RECENT_TURNS_SCAN,
        None,
        None,
        "desc",
        None,
    )
    raw_items = list(getattr(items_page, "data", None) or [])
    chronological = list(reversed(raw_items))
    extracted: list[tuple[str, str, bool]] = []
    for item in chronological:
        data = getattr(item, "data", None)
        role = getattr(data, "role", None)
        if (
            getattr(item, "type", "message") == "message"
            and role in {"user", "assistant"}
            and not getattr(data, "is_meta", False)
        ):
            text = _extract_item_text(item)
            if text:
                extracted.append((str(role), text, bool(getattr(data, "interrupted", False))))
    selected = extracted[-clamped_limit:]
    latest_assistant_idx = max(
        (idx for idx, (role, _text, _intr) in enumerate(selected) if role == "assistant"),
        default=-1,
    )
    sanitized_turns: list[dict[str, Any]] = []
    for idx, (role, raw_text, interrupted) in enumerate(selected):
        max_chars = (
            MAX_FULL_LATEST_CHARS
            if full_latest and idx == latest_assistant_idx
            else MAX_TURN_HISTORY_ITEM_CHARS
        )
        clean_text = sanitize_for_voice_context(raw_text, max_chars=max_chars, preserve_tail=True)
        if clean_text:
            sanitized_turns.append(
                {
                    "role": role,
                    "text": clean_text,
                    "interrupted": interrupted,
                    "_is_latest_assistant": idx == latest_assistant_idx,
                }
            )
    # Enforce total payload ceiling, preserving newest turns (and never dropping latest assistant).
    kept_reversed: list[dict[str, Any]] = []
    remaining = MAX_RECENT_TURNS_TOTAL_CHARS
    for turn in reversed(sanitized_turns):
        is_latest = bool(turn.pop("_is_latest_assistant", False))
        text = turn["text"]
        if len(text) <= remaining or is_latest:
            if len(text) > remaining:
                turn["text"] = sanitize_for_voice_context(
                    text, max_chars=max(200, remaining), preserve_tail=True
                )
            kept_reversed.append(turn)
            remaining = max(0, remaining - len(turn["text"]))
        elif remaining <= 0:
            break
    turns = list(reversed(kept_reversed))
    return {
        "target_session_id": target_session_id,
        "count": len(turns),
        "turns": turns,
    }


async def read_session_context(
    conversation_store: Any,
    target_session_id: str,
    *,
    context_mode: str = "sanitized",
) -> dict[str, Any]:
    """Read structured metadata, PRs, child sub-agents, and journal context for the session."""
    conv, activity = await _require_target_conversation(conversation_store, target_session_id)
    include_prose = context_mode != "metadata_only"
    pending_approvals = _resolve_pending_elicitation_count(target_session_id, activity, conv)
    status_label = str(getattr(activity, "live_status", None) or "idle")
    git_branch = _sanitize_identifier(getattr(conv, "git_branch", None), max_chars=80)
    effective_model = _sanitize_identifier(
        getattr(conv, "reported_model", None) or getattr(conv, "model_override", None),
        max_chars=80,
    )
    reasoning_effort = _sanitize_identifier(getattr(conv, "reasoning_effort", None), max_chars=32)
    result: dict[str, Any] = {
        "target_session_id": target_session_id,
        "status": status_label,
        "pending_approvals": pending_approvals,
        "background_work_running": bool(getattr(conv, "background_work_running", False)),
    }
    if git_branch:
        result["git_branch"] = git_branch
    if effective_model:
        result["model"] = effective_model
    if reasoning_effort:
        result["reasoning_effort"] = reasoning_effort
    if include_prose:
        if title := _sanitize_context_field(getattr(conv, "title", None), max_chars=80):
            result["session_title"] = title
        if workspace := _shorten_workspace(getattr(conv, "workspace", None), max_chars=80):
            result["workspace"] = workspace
        if task_summary := _sanitize_context_field(
            getattr(conv, "task_summary", None), max_chars=200
        ):
            result["task_summary"] = task_summary
        if blocked_on := _sanitize_context_field(getattr(conv, "blocked_on", None), max_chars=160):
            result["blocked_on"] = blocked_on

    pull_requests = await _read_linked_prs_context(
        conversation_store, target_session_id, include_title=include_prose
    )
    child_sessions = await _read_child_sessions_context(
        conversation_store, target_session_id, include_prose=include_prose
    )
    result["pull_requests"] = pull_requests
    result["child_sessions"] = child_sessions
    if include_prose:
        plan_summary, journal_entries = await _read_journal_context(
            conversation_store, target_session_id
        )
        if plan_summary is not None:
            result["current_plan"] = plan_summary
        result["journal_entries"] = journal_entries
    else:
        result["context_mode"] = "metadata_only"
        result["journal_entries"] = []
    return result


async def read_pending_approvals(
    conversation_store: Any,
    target_session_id: str,
    *,
    context_mode: str = "sanitized",
) -> dict[str, Any]:
    """Read sanitized pending approval/question details waiting in the target coding session."""
    conv, activity = await _require_target_conversation(conversation_store, target_session_id)
    pending_count = _resolve_pending_elicitation_count(target_session_id, activity, conv)
    if context_mode == "metadata_only":
        return {
            "target_session_id": target_session_id,
            "context_mode": "metadata_only",
            "pending_count": pending_count,
            "approvals": [],
            "note": "Approval prompt text is restricted by server policy.",
        }
    raw_events = pending_elicitations.snapshot_for(target_session_id)
    approvals: list[dict[str, Any]] = []
    for event in raw_events[:MAX_PENDING_APPROVAL_DETAILS]:
        projected = pending_elicitations.project_for_peek(event)
        entry: dict[str, Any] = {}
        eid = _sanitize_identifier(projected.get("elicitation_id"), max_chars=80)
        if eid:
            entry["elicitation_id"] = eid
        prompt = _sanitize_context_field(
            projected.get("prompt"), max_chars=MAX_APPROVAL_PROMPT_CHARS
        )
        if prompt:
            entry["prompt"] = prompt
        raw_fields = projected.get("fields")
        if isinstance(raw_fields, list):
            clean_fields = [
                f
                for f in (_sanitize_identifier(item, max_chars=40) for item in raw_fields[:8])
                if f
            ]
            if clean_fields:
                entry["fields"] = clean_fields
        if entry:
            approvals.append(entry)
    result: dict[str, Any] = {
        "target_session_id": target_session_id,
        "pending_count": pending_count,
        "approvals": approvals,
    }
    if pending_count > 0 and not approvals:
        result["note"] = "Approval prompt details are waiting in the chat UI."
    return result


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

    async def _read_recent_turns(
        target_session_id: str,
        limit: int,
        full_latest: bool,
    ) -> dict[str, Any]:
        context_mode = load_voice_config(server_config).live_context_mode
        return await read_recent_turns(
            conversation_store,
            target_session_id,
            limit=limit,
            full_latest=full_latest,
            context_mode=context_mode,
        )

    async def _read_session_context(target_session_id: str) -> dict[str, Any]:
        context_mode = load_voice_config(server_config).live_context_mode
        return await read_session_context(
            conversation_store,
            target_session_id,
            context_mode=context_mode,
        )

    async def _read_pending_approvals(target_session_id: str) -> dict[str, Any]:
        context_mode = load_voice_config(server_config).live_context_mode
        return await read_pending_approvals(
            conversation_store,
            target_session_id,
            context_mode=context_mode,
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
        read_recent_turns=_read_recent_turns,
        read_session_context=_read_session_context,
        read_pending_approvals=_read_pending_approvals,
    )
