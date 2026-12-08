"""Discovery, filtering, and pagination of local Prime Agent sessions.

Queries ``prime-agent sessions --all --json`` on the host and categorizes
sessions to mirror Prime Agent's interactive agents view (``running``,
``idle``, ``inactive``), supporting search and pagination without importing
hundreds of sessions into Omnigent's sidebar up front.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from typing import Any

from omnigent.harnesses.prime_native.bridge import _resolve_prime_binary

_logger = logging.getLogger(__name__)

_QUERY_TIMEOUT_S = 15.0
_CACHE_TTL_S = 5.0
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_FIRST_MESSAGE_MAX_CHARS = 240

_STATUS_RANK = {"running": 0, "idle": 1, "inactive": 2}
_VALID_STATUSES = frozenset({"all", "running", "idle", "inactive"})

_cache_lock = threading.Lock()
_cache_monotonic: float = 0.0
_cache_rows: list[dict[str, Any]] | None = None


def clear_prime_sessions_cache() -> None:
    """Invalidate the short-lived host cache of ``prime-agent sessions --all --json``."""
    global _cache_monotonic, _cache_rows
    with _cache_lock:
        _cache_monotonic = 0.0
        _cache_rows = None


def _fetch_all_prime_sessions(*, refresh: bool = False) -> list[dict[str, Any]]:
    """Run ``prime-agent sessions --all --json`` with a short TTL cache."""
    global _cache_monotonic, _cache_rows
    now = time.monotonic()
    if not refresh:
        with _cache_lock:
            if _cache_rows is not None and (now - _cache_monotonic) < _CACHE_TTL_S:
                return _cache_rows

    try:
        proc = subprocess.run(
            [_resolve_prime_binary(), "sessions", "--all", "--json"],
            capture_output=True,
            text=True,
            timeout=_QUERY_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("prime-agent CLI not found on host") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"prime-agent sessions --all --json timed out after {_QUERY_TIMEOUT_S:.0f}s"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"failed to run prime-agent: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"prime-agent sessions --all --json exited with {proc.returncode}"
            + (f": {detail[:240]}" if detail else "")
        )

    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError("prime-agent sessions --all --json returned invalid JSON") from exc

    raw_sessions = payload.get("sessions") if isinstance(payload, dict) else None
    rows = (
        [row for row in raw_sessions if isinstance(row, dict)]
        if isinstance(raw_sessions, list)
        else []
    )
    with _cache_lock:
        _cache_rows = rows
        _cache_monotonic = time.monotonic()
    return rows


def _classify_session(row: dict[str, Any]) -> tuple[str, bool]:
    """Return ``(status, is_live)`` for one raw prime-agent session row."""
    has_worker = bool(row.get("workerState") or row.get("workerPid"))
    if not has_worker:
        return "inactive", False
    is_working = (
        row.get("activity") == "working"
        or bool(row.get("isStreaming"))
        or bool(row.get("isRunningTools"))
        or bool(row.get("isBashRunning"))
    )
    return ("running" if is_working else "idle"), True


def _extract_model_label(row: dict[str, Any]) -> str | None:
    model = row.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    if isinstance(model, dict):
        for key in ("id", "name"):
            val = model.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_cost(row: dict[str, Any]) -> float | None:
    for key in ("totalUsage", "usage"):
        usage = row.get(key)
        if isinstance(usage, dict):
            cost = usage.get("cost")
            if isinstance(cost, (int, float)):
                return round(float(cost), 6)
    return None


def _normalize_row(row: dict[str, Any]) -> dict[str, Any] | None:
    session_id = row.get("sessionId") or row.get("id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    session_id = session_id.strip()

    status, is_live = _classify_session(row)
    active_raw = row.get("activeSessionId")
    active_session_id = (
        active_raw.strip()
        if is_live and isinstance(active_raw, str) and active_raw.strip()
        else None
    )

    name_raw = row.get("sessionName") or row.get("name")
    name = name_raw.strip() if isinstance(name_raw, str) and name_raw.strip() else None

    first_msg_raw = row.get("firstMessage")
    first_message: str | None = None
    if isinstance(first_msg_raw, str):
        cleaned = " ".join(first_msg_raw.split())
        if cleaned and cleaned != "(no messages)":
            first_message = cleaned[:_FIRST_MESSAGE_MAX_CHARS]

    cwd_raw = row.get("cwd")
    cwd = cwd_raw.strip() if isinstance(cwd_raw, str) and cwd_raw.strip() else None

    msg_count = row.get("messageCount")
    tool_count = row.get("toolUseCount")
    attached = row.get("attachedClients")

    return {
        "session_id": session_id,
        "active_session_id": active_session_id,
        "name": name,
        "first_message": first_message,
        "cwd": cwd,
        "status": status,
        "is_live": is_live,
        "lifecycle": str(row.get("lifecycle") or "live"),
        "activity": str(row.get("activity") or "idle"),
        "model": _extract_model_label(row),
        "message_count": int(msg_count) if isinstance(msg_count, int) else 0,
        "tool_use_count": int(tool_count) if isinstance(tool_count, int) else 0,
        "cost": _extract_cost(row),
        "created_at": row.get("created") if isinstance(row.get("created"), str) else None,
        "modified_at": row.get("modified") if isinstance(row.get("modified"), str) else None,
        "attached_clients": int(attached) if isinstance(attached, int) else 0,
    }


def _matches_query(item: dict[str, Any], needle: str) -> bool:
    for field in ("name", "first_message", "cwd", "session_id", "active_session_id", "model"):
        val = item.get(field)
        if isinstance(val, str) and needle in val.lower():
            return True
    return False


def list_prime_sessions(
    *,
    status: str = "all",
    query: str | None = None,
    limit: int = _DEFAULT_LIMIT,
    offset: int = 0,
    refresh: bool = False,
    include_drafts: bool = False,
    include_subagents: bool = False,
) -> dict[str, Any]:
    """Return categorized, searchable, paginated Prime Agent sessions on this host."""
    status_norm = (status or "all").strip().lower()
    if status_norm not in _VALID_STATUSES:
        status_norm = "all"
    limit_clamped = max(1, min(int(limit), _MAX_LIMIT))
    offset_clamped = max(0, int(offset))
    needle = (query or "").strip().lower()

    raw_rows = _fetch_all_prime_sessions(refresh=refresh)

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    counts = {"running": 0, "idle": 0, "inactive": 0, "total": 0}

    for row in raw_rows:
        if not include_drafts and row.get("lifecycle") == "draft":
            continue
        if not include_subagents and row.get("rlmDepth", 0) not in (0, None):
            continue
        item = _normalize_row(row)
        if item is None or item["session_id"] in seen_ids:
            continue
        seen_ids.add(item["session_id"])
        counts[item["status"]] += 1
        counts["total"] += 1
        normalized.append(item)

    filtered = [
        item
        for item in normalized
        if (status_norm == "all" or item["status"] == status_norm)
        and (not needle or _matches_query(item, needle))
    ]
    # Sort within each status bucket newest-first by modified_at, then by status rank.
    filtered.sort(key=lambda item: item["modified_at"] or "", reverse=True)
    filtered.sort(key=lambda item: _STATUS_RANK.get(item["status"], 99))

    total_filtered = len(filtered)
    page = filtered[offset_clamped : offset_clamped + limit_clamped]
    has_more = (offset_clamped + len(page)) < total_filtered

    return {
        "counts": counts,
        "sessions": page,
        "total_filtered": total_filtered,
        "has_more": has_more,
    }
