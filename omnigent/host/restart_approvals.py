"""Retire approvals whose runner was lost when its host restarted."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import quote

import httpx

from omnigent.harness_capabilities import Elicitation, Resume
from omnigent.harness_plugins import harness_capabilities, native_agents

_logger = logging.getLogger(__name__)

# Same ancestry labels that omnigent.runner.routing.routing_host_session follows.
_SIDE_CHAT_LABEL_KEY = "omnigent.side_chat"
_SIDE_CHAT_SOURCE_LABEL_KEY = "omnigent.side_chat.source_id"
# Codex child threads store their native thread id in a label instead of external_session_id.
_CODEX_SUBAGENT_THREAD_ID_LABEL_KEY = "omnigent.codex_native.subagent_thread_id"
_MAX_ANCESTOR_READS = 16

RESTART_NOTICE = (
    "The host restarted and interrupted your pending tool approval(s). "
    "The corresponding commands were not run. Their old approval cards are cancelled. "
    "Do not automatically repeat these commands. Wait for a fresh user request and a fresh "
    "approval before running a replacement. Acknowledge this interruption notice."
)


def _approval_native_agent_names() -> frozenset[str]:
    """Return registered native coding-agent names that support approvals and warm resume.

    Scoped to native agents declared in :func:`omnigent.harness_plugins.native_agents`
    whose harness declares a non-``NONE`` :class:`~omnigent.harness_capabilities.Elicitation`
    capability and ``WARM_REATTACH`` resume. Non-native SDK/CLI harnesses and
    elicitation-less native harnesses (such as ``pi-native`` and ``antigravity-native``)
    are excluded.
    """
    capabilities = harness_capabilities()
    return frozenset(
        agent.agent_name
        for agent in native_agents()
        if (cap := capabilities.get(agent.harness)) is not None
        and cap.elicitation is not Elicitation.NONE
        and cap.resume is Resume.WARM_REATTACH
    )


def _created_before_startup(session: Mapping[str, object], startup_second: int) -> bool:
    """Conservatively exclude sessions created in or after the host's startup second."""
    created_at = session.get("created_at")
    return (
        isinstance(created_at, (int, float))
        and not isinstance(created_at, bool)
        and created_at < startup_second
    )


def _has_native_session_id(session: Mapping[str, object]) -> bool:
    """Whether *session* carries a resumable native session or Codex child-thread id."""
    external_id = session.get("external_session_id")
    if isinstance(external_id, str) and external_id:
        return True
    labels = session.get("labels")
    if isinstance(labels, Mapping):
        thread_id = labels.get(_CODEX_SUBAGENT_THREAD_ID_LABEL_KEY)
        if isinstance(thread_id, str) and thread_id:
            return True
    return False


def _ancestor_link(session: Mapping[str, object]) -> tuple[str | None, str | None, bool]:
    """Return ``(ancestor_id, root_id, is_side_chat_hop)`` mirroring ``routing_host_session``."""
    kind = session.get("kind")
    parent_id = session.get("parent_session_id")
    root_id = session.get("root_conversation_id")
    normalized_root = root_id if isinstance(root_id, str) and root_id else None
    labels = session.get("labels")
    side_chat_flag = isinstance(labels, Mapping) and labels.get(_SIDE_CHAT_LABEL_KEY) == "1"
    if kind == "sub_agent" or (kind is None and isinstance(parent_id, str) and parent_id):
        if isinstance(parent_id, str) and parent_id:
            return parent_id, normalized_root, False
        return None, normalized_root, False
    if (kind is None or kind == "default") and side_chat_flag and isinstance(labels, Mapping):
        source_id = labels.get(_SIDE_CHAT_SOURCE_LABEL_KEY)
        if isinstance(source_id, str) and source_id:
            return source_id, None, True
    return None, None, False


async def _resolve_effective_host_id(
    session: Mapping[str, object],
    *,
    read_session: Callable[[str], Awaitable[Mapping[str, object] | None]],
) -> str | None:
    """Resolve effective host affinity through ancestry, matching ``routing_host_session``."""
    direct_host = session.get("host_id")
    if isinstance(direct_host, str) and direct_host:
        return direct_host
    session_id = session.get("id")
    visited: set[str] = {session_id} if isinstance(session_id, str) and session_id else set()
    reads = 0
    current: Mapping[str, object] = session
    root_id: str | None = None
    while True:
        ancestor_id, next_root_id, is_side_chat = _ancestor_link(current)
        if next_root_id is not None:
            root_id = next_root_id
        if ancestor_id is None or ancestor_id in visited:
            break
        if reads >= _MAX_ANCESTOR_READS:
            return None
        if (
            reads + 1 == _MAX_ANCESTOR_READS
            and root_id not in (None, ancestor_id)
            and root_id not in visited
        ):
            break
        reads += 1
        visited.add(ancestor_id)
        ancestor = await read_session(ancestor_id)
        if ancestor is None:
            break
        if (
            is_side_chat
            and current.get("runner_id") is not None
            and current.get("runner_id") != ancestor.get("runner_id")
        ):
            return None
        ancestor_host = ancestor.get("host_id")
        if isinstance(ancestor_host, str) and ancestor_host:
            return ancestor_host
        current = ancestor

    if root_id is not None and root_id not in visited:
        if reads >= _MAX_ANCESTOR_READS:
            return None
        root = await read_session(root_id)
        if root is not None:
            root_host = root.get("host_id")
            return root_host if isinstance(root_host, str) and root_host else None
    return None


async def retire_restart_approvals(
    client: httpx.AsyncClient,
    *,
    host_id: str,
    started_at: float,
    runner_is_live: Callable[[str], bool],
) -> int:
    """Cancel pre-existing dead-runner approvals, then notify their native session.

    Called once per host process, never for a surviving tunnel reconnect.
    Cancellation uses the existing resolver and cannot replay the old command.
    A notice is submitted once; an ambiguous HTTP failure is not retried.
    Session creation timestamps use integer seconds while ``started_at`` is a
    fractional epoch float, so sessions created during or after ``int(started_at)``
    are conservatively excluded. Native child sessions without their own
    ``host_id`` inherit host ownership through ancestry (matching
    :func:`omnigent.runner.routing.routing_host_session`) and are cancelled and
    notified through the child's own session URL.
    """
    eligible_agents = _approval_native_agent_names()
    startup_second = int(started_at)
    sessions_by_id: dict[str, Mapping[str, object]] = {}
    snapshots_by_id: dict[str, Mapping[str, object] | None] = {}
    processed_sessions: set[str] = set()

    async def fetch_snapshot(session_id: str) -> Mapping[str, object] | None:
        if session_id in snapshots_by_id:
            return snapshots_by_id[session_id]
        path = f"/v1/sessions/{quote(session_id, safe='')}"
        snapshot_response = await client.get(path, params={"include_items": "false"})
        if snapshot_response.status_code == 404:
            snapshots_by_id[session_id] = None
            return None
        snapshot_response.raise_for_status()
        snapshot = snapshot_response.json()
        if not isinstance(snapshot, dict) or snapshot.get("id") != session_id:
            snapshots_by_id[session_id] = None
            return None
        snapshots_by_id[session_id] = snapshot
        sessions_by_id[session_id] = snapshot
        return snapshot

    def is_eligible_session(session: Mapping[str, object]) -> bool:
        runner_id = session.get("runner_id")
        return (
            _created_before_startup(session, startup_second)
            and _has_native_session_id(session)
            and session.get("agent_name") in eligible_agents
            and not (isinstance(runner_id, str) and runner_is_live(runner_id))
        )

    async def retire_session(session_id: str) -> int:
        if session_id in processed_sessions:
            return 0
        processed_sessions.add(session_id)
        path = f"/v1/sessions/{quote(session_id, safe='')}"
        mirrored_targets: list[str] = []
        session_notified = 0
        try:
            snapshot = await fetch_snapshot(session_id)
            if snapshot is None or not is_eligible_session(snapshot):
                return 0
            effective_host = await _resolve_effective_host_id(
                snapshot, read_session=fetch_snapshot
            )
            if effective_host != host_id:
                return 0
            raw_pending = snapshot.get("pending_elicitations")
            pending = raw_pending if isinstance(raw_pending, list) else []
            cancelled = 0
            for approval in pending:
                if not isinstance(approval, dict):
                    continue
                approval_params = approval.get("params")
                target = (
                    approval_params.get("target_session_id")
                    if isinstance(approval_params, dict)
                    else None
                )
                if target is not None and target != session_id:
                    # Ancestor snapshots mirror child approvals. Resolve and notify
                    # through the owning child's URL instead of the ancestor's.
                    if isinstance(target, str) and target and target not in mirrored_targets:
                        mirrored_targets.append(target)
                    continue
                elicitation_id = approval.get("elicitation_id")
                if not isinstance(elicitation_id, str) or not elicitation_id:
                    continue
                result = await client.post(
                    f"{path}/elicitations/{quote(elicitation_id, safe='')}/resolve",
                    json={"action": "cancel"},
                )
                result.raise_for_status()
                cancelled += 1
            if cancelled:
                # Message dispatch resumes the stored native ID; it never replays a tool.
                notice = await client.post(
                    f"{path}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": RESTART_NOTICE}],
                        },
                    },
                )
                notice.raise_for_status()
                session_notified = 1
                _logger.info("Retired %d restart approvals for session %s", cancelled, session_id)
        except httpx.HTTPError:
            _logger.exception("Could not retire restart approvals for session %s", session_id)
        for target_id in mirrored_targets:
            session_notified += await retire_session(target_id)
        return session_notified

    notified = 0
    after: str | None = None
    seen_cursors: set[str] = set()
    while True:
        params: dict[str, str | int] = {"kind": "any", "visibility": "all", "limit": 100}
        if after is not None:
            params["after"] = after
        response = await client.get("/v1/sessions", params=params)
        response.raise_for_status()
        page = response.json()
        rows = [row for row in page.get("data", []) if isinstance(row, dict)]
        for row in rows:
            row_id = row.get("id")
            if isinstance(row_id, str) and row_id:
                sessions_by_id.setdefault(row_id, row)
        for row in rows:
            session_id = row.get("id")
            if (
                not isinstance(session_id, str)
                or not session_id
                or session_id in processed_sessions
                or not row.get("pending_elicitations_count")
                or not is_eligible_session(row)
            ):
                continue
            row_host = row.get("host_id")
            if isinstance(row_host, str) and row_host:
                if row_host != host_id:
                    continue
            else:
                ancestor_id, _, _ = _ancestor_link(row)
                if ancestor_id is None:
                    continue
                known_ancestor = sessions_by_id.get(ancestor_id)
                if known_ancestor is not None:
                    known_host = known_ancestor.get("host_id")
                    if isinstance(known_host, str) and known_host and known_host != host_id:
                        continue
            notified += await retire_session(session_id)
        if not page.get("has_more"):
            return notified
        cursor = page.get("last_id")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Session pagination did not advance during restart recovery")
        seen_cursors.add(cursor)
        after = cursor
