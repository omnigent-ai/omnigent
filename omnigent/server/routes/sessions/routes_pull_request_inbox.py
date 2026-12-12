"""``GET /v1/inbox/pull-requests``: every pull request linked to the viewer's sessions."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import batched
from typing import Literal, cast

from fastapi import APIRouter, Depends, Query, Request

from omnigent.db.utils import shared_read_scope
from omnigent.debug_logging import debug_event
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import session_pull_requests as server_prs
from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS, agent_scope_enabled
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._sessions.helpers import (
    SessionLiveness,
    _session_status_from_cache,
    _session_status_with_child_rollup,
)
from omnigent.server.routes._sessions.orchestration import (
    _list_status_with_starting,
    _settle_orphaned_running_rows,
)
from omnigent.server.routes.sessions.routes_core import _without_side_chats
from omnigent.server.schemas import (
    InboxPullRequest,
    InboxPullRequestList,
    InboxPullRequestSession,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import RUN_INTERRUPTED_AT_LABEL_KEY
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.session_pull_request_store import (
    MAX_IDS_PER_QUERY,
    PullRequestSessionsPage,
    SessionPullRequests,
)
from omnigent.util.session_lifecycle import title_without_closed_marker

_logger = logging.getLogger(__name__)

DEFAULT_SESSIONS_PER_PAGE = 50
MAX_SESSIONS_PER_PAGE = 100
# Sub-agents, archived sessions and sessions without PRs hold grants too, so a
# page reads this many of the viewer's grants per requested session before stopping.
SCANNED_ROWS_PER_SESSION = 10
# Grants an agent's scope hides don't count toward the scan, so they get a cap
# of their own. Once a page reads more than this many, even after it has its
# sessions, its cursor depends on hidden ids and forged cursors can locate them.
MAX_HIDDEN_ROWS_PER_PAGE = MAX_SESSIONS_PER_PAGE * SCANNED_ROWS_PER_SESSION
# A session links up to 50 PRs, so this bounds the response, not the first session.
MAX_PULL_REQUEST_LINKS_PER_PAGE = 500
# The browser auto-loads up to five pages, so one tab open starts at most five
# times this many host refreshes; a refreshed session then waits FRESHNESS_S.
MAX_REFRESHES_PER_REQUEST = 20
# The running roll-up is best effort: it checks only a session's newest
# sub-agents, so an older one still running leaves the session idle here.
CHILDREN_READ_PER_SESSION = 16
MAX_CURSOR_LENGTH = 512
_CURSOR_ID = re.compile(r"[0-9a-f]{32}")
_KNOWN_STATES = frozenset({"OPEN", "MERGED", "CLOSED"})
PullRequestState = Literal["OPEN", "MERGED", "CLOSED"]


def require_inbox_pull_requests(request: Request) -> None:
    """Refuse the Inbox pull request list unless the server enables it."""
    flags = getattr(request.app.state, "feature_flags", FeatureFlags())
    if not flags.enabled(Feature.INBOX_PULL_REQUESTS):
        raise OmnigentError("Not found", code=ErrorCode.NOT_FOUND)


def _encode_cursor(session_id: str) -> str:
    raw = json.dumps([session_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> str:
    """Parse a ``next_cursor``: a position among the viewer's own grants, whatever id it names."""
    invalid = OmnigentError("Invalid cursor", code=ErrorCode.INVALID_INPUT)
    if len(cursor) > MAX_CURSOR_LENGTH:
        raise invalid
    try:
        position = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise invalid from None
    if (
        not isinstance(position, list)
        or len(position) != 1
        or not isinstance(position[0], str)
        or not _CURSOR_ID.fullmatch(position[0])
    ):
        raise invalid
    return position[0]


@dataclass
class _Scan:
    sessions: list[Conversation]
    page: PullRequestSessionsPage
    documents: dict[str, SessionPullRequests]
    levels: dict[str, int | None]


def _run_interrupted_at(conv: Conversation) -> float | None:
    # Labels are free text, so junk values read as not interrupted.
    try:
        value = float((conv.labels or {}).get(RUN_INTERRUPTED_AT_LABEL_KEY, ""))
    except ValueError:
        return None
    return value if value > 0 and value != float("inf") else None


def register_pull_request_inbox_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    pull_request_refresher: server_prs.PullRequestRefresher | None = None,
) -> None:
    """Register ``GET /inbox/pull-requests`` on *router*."""

    @router.get(
        "/inbox/pull-requests",
        response_model=InboxPullRequestList,
        dependencies=[Depends(require_inbox_pull_requests)],
    )
    async def list_inbox_pull_requests(
        request: Request,
        include_archived: bool = Query(default=False),
        limit: int = Query(default=DEFAULT_SESSIONS_PER_PAGE, ge=1, le=MAX_SESSIONS_PER_PAGE),
        after: str | None = Query(default=None),
    ) -> InboxPullRequestList:
        """
        List one page of the pull requests linked to the viewer's sessions.

        :param include_archived: Whether archived sessions' PRs are listed.
        :param limit: The most sessions the page's PRs come from.
        :param after: The previous page's ``next_cursor``.
        """
        started = time.monotonic()
        user_id = require_user(request, auth_provider)
        position = _decode_cursor(after) if after else None
        pull_request_store = server_prs.open_store(conversation_store)
        if pull_request_store is None:
            return InboxPullRequestList()

        def scan() -> _Scan:
            with shared_read_scope():
                visible_to_agent: Callable[[list[str]], set[str]] | None = None
                if agent_scope_enabled(request):
                    hidden_ids = request.app.state.agent_session_scope.hidden_ids_filter(request)

                    def visible_to_agent(ids: list[str]) -> set[str]:
                        # A grant without a session can't be checked, so it is left out too.
                        by_id = conversation_store.get_conversations(
                            ids, label_keys=SESSION_SCOPE_LABEL_KEYS
                        )
                        return set(by_id) - hidden_ids(list(by_id.values()))

                # Hidden grants must not count toward the page, or forged
                # cursors could locate them by where pages end.
                page = pull_request_store.pull_request_sessions_page(
                    accessible_by=user_id,
                    include_archived=include_archived,
                    after=position,
                    limit=limit,
                    max_scanned=limit * SCANNED_ROWS_PER_SESSION,
                    max_links=MAX_PULL_REQUEST_LINKS_PER_PAGE,
                    visible=visible_to_agent,
                    max_hidden=MAX_HIDDEN_ROWS_PER_PAGE,
                )
                by_id: dict[str, Conversation] = {}
                for ids in batched(
                    [each.conversation_id for each in page.sessions], MAX_IDS_PER_QUERY
                ):
                    by_id.update(conversation_store.get_conversations(list(ids)))
            sessions = _without_side_chats(
                [conv for each in page.sessions if (conv := by_id.get(each.conversation_id))]
            )
            return _Scan(
                sessions=sessions,
                page=page,
                documents={each.conversation_id: each.pull_requests for each in page.sessions},
                levels={each.conversation_id: each.level for each in page.sessions},
            )

        scanned = await asyncio.to_thread(scan)
        documents = scanned.documents
        listed = scanned.sessions

        def owns(conv: Conversation) -> bool:
            return (
                user_id is None
                or permission_store is None
                or (scanned.levels.get(conv.id) or 0) >= LEVEL_OWNER
            )

        await _settle_orphaned_running_rows(
            listed,
            conversation_store=conversation_store,
            request=request,
            liveness_lookup=liveness_lookup,
            host_store=getattr(request.app.state, "host_store", None),
            host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
            # Only an owner's read may settle a row, as in the session list.
            may_settle=owns,
        )

        def read_children() -> dict[str, list[str]]:
            # A running session rolls up as running whatever its children do.
            parents = [
                conv.id
                for conv in listed
                if _session_status_from_cache(conv.id, conv.live_status) != "running"
            ]
            with shared_read_scope():
                return pull_request_store.newest_children(parents, CHILDREN_READ_PER_SESSION)

        children = await asyncio.to_thread(read_children) if listed else {}
        statuses = {
            conv.id: _list_status_with_starting(
                _session_status_with_child_rollup(
                    conv.id, children.get(conv.id, []), conv.live_status
                ),
                conv.id,
                conv.labels,
            )
            for conv in listed
        }
        # Clients read liveness only for running sessions.
        running = [conv.id for conv in listed if statuses[conv.id] == "running"]
        liveness = (
            await asyncio.to_thread(liveness_lookup, running)
            if liveness_lookup is not None and running
            else {}
        )

        now = time.time()
        refreshes = 0
        refresh_pending = False
        if pull_request_refresher is not None:
            for conv in listed:
                # Only the owner's read refreshes, so a shared viewer can't make
                # the owner's host do work.
                if (
                    refreshes < MAX_REFRESHES_PER_REQUEST
                    and owns(conv)
                    and server_prs.has_stale_state(documents[conv.id], now=now)
                    and pull_request_refresher.request(conv.id)
                ):
                    refreshes += 1
                refresh_pending = refresh_pending or pull_request_refresher.refreshing(conv.id)

        by_url: dict[str, InboxPullRequest] = {}
        for conv in listed:
            session_liveness = liveness.get(conv.id)
            for entry in documents[conv.id].entries:
                state = (
                    cast(PullRequestState, entry.state) if entry.state in _KNOWN_STATES else None
                )
                linked = InboxPullRequestSession(
                    id=conv.id,
                    title=title_without_closed_marker(conv.title),
                    status=statuses[conv.id],
                    updated_at=conv.updated_at,
                    archived=conv.archived,
                    run_interrupted_at=_run_interrupted_at(conv),
                    relationship=entry.relationship,
                    runner_online=session_liveness.runner_online if session_liveness else None,
                    host_online=session_liveness.host_online if session_liveness else None,
                )
                pull_request = by_url.get(entry.url)
                if pull_request is None:
                    by_url[entry.url] = InboxPullRequest(
                        url=entry.url,
                        provider=entry.provider,
                        host=entry.host,
                        repository=entry.repository,
                        number=entry.number,
                        title=entry.title,
                        state=state,
                        is_draft=entry.is_draft,
                        state_checked_at=entry.state_checked_at,
                        last_seen_at=entry.last_seen_at,
                        sessions=[linked],
                    )
                    continue
                pull_request.sessions.append(linked)
                pull_request.last_seen_at = max(pull_request.last_seen_at, entry.last_seen_at)
                # Sessions refresh separately, so the most recent check wins.
                if (entry.state_checked_at or 0) > (pull_request.state_checked_at or 0):
                    pull_request.state = state
                    pull_request.is_draft = entry.is_draft
                    pull_request.state_checked_at = entry.state_checked_at
                    pull_request.title = entry.title or pull_request.title
                elif pull_request.title is None:
                    pull_request.title = entry.title

        # Pages follow session ids, so recency is restored within the page.
        for pull_request in by_url.values():
            pull_request.sessions.sort(key=lambda linked: (-linked.updated_at, linked.id))
        data = sorted(by_url.values(), key=lambda pr: (-pr.last_seen_at, pr.url))
        _logger.info(
            "Listed inbox pull requests",
            extra=debug_event(
                "inbox_pull_requests_listed",
                sessions_listed=len(listed),
                rows_scanned=scanned.page.scanned,
                unreadable_skipped=scanned.page.unreadable,
                prs_returned=len(data),
                refreshes_requested=refreshes,
                has_next_page=scanned.page.next_cursor is not None,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            ),
        )
        next_cursor = scanned.page.next_cursor
        return InboxPullRequestList(
            data=data,
            next_cursor=_encode_cursor(next_cursor) if next_cursor else None,
            refresh_pending=refreshes > 0 or refresh_pending,
        )
