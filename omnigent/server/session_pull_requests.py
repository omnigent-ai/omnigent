"""Server-side state for the Pull Requests tab.

The server owns which pull requests belong to a session
(:class:`~omnigent.stores.session_pull_request_store.SessionPullRequestStore`).
The session's runner or host is the only forge client. It reports the PRs it
discovers, as ``external_pull_requests`` events and in the ``prs`` of each
response the server proxies, and fetches details for the PR the server names.
The server vouches for that PR (:func:`vouch`), so a host serves it even if it
never recorded it, and answers with its own list, so the tab shows the same
PRs whether or not the host is online.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from omnigent.db.db_models import current_workspace_id
from omnigent.git_providers import provider_display
from omnigent.server.schemas import SessionPullRequest, SessionPullRequestList
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    PullRequestPage,
    PullRequestReport,
    SessionPullRequests,
    SessionPullRequestStore,
    SessionSummary,
    StoredPullRequest,
)

_logger = logging.getLogger(__name__)

# Bounds what one report can write; a session keeps at most 50 PRs.
_MAX_REPORTED_PRS = 200
_RELATIONSHIPS = frozenset({"created", "worked_on", "attached", "inferred"})
# How long a stored state counts as current; older open PRs are refreshed when listed.
FRESHNESS_S = 300.0
_ATTEMPTS_MAX = 10_000

# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URLs; queries scope rows
_stores: dict[tuple[str, str | None], SessionPullRequestStore] = {}
_stores_lock = threading.Lock()


def cached_database_urls() -> set[str]:
    """Return a snapshot of cached database URLs for test cleanup."""
    with _stores_lock:
        return {url for key in _stores for url in key if url is not None}


def clear_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget matching stores, optionally checking each store before removing it."""
    with _stores_lock:
        for key in [key for key in _stores if database_uri in key]:
            if predicate is None or predicate(_stores[key]):
                del _stores[key]


def open_store(conversation_store: object) -> SessionPullRequestStore | None:
    """Return the PR store beside the session metadata, or ``None`` without a SQL backend.

    :param conversation_store: The server's conversation store; PRs live in the
        database at its ``storage_location`` and run labels at its
        ``conversation_storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    conversation_location = getattr(conversation_store, "conversation_storage_location", None)
    if not isinstance(conversation_location, str) or not conversation_location:
        conversation_location = None
    key = (location, conversation_location)
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            try:
                store = SessionPullRequestStore(location, conversation_location)
            except Exception:
                _logger.warning("Session pull request storage is unavailable", exc_info=True)
                return None
            _stores[key] = store
        return store


class _ReportedPullRequest(BaseModel):
    """One PR as a runner's or host's registry describes it."""

    model_config = ConfigDict(extra="ignore")

    url: Annotated[str, StringConstraints(max_length=2048, pattern=r"^https?://\S+$")]
    # Hosts that predate git providers report only GitHub PRs and omit the field.
    provider: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "github"
    host: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    repository: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    number: int = Field(ge=0)
    # Newer hosts may report relationships this server doesn't know; they read as worked_on.
    relationship: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    first_seen_at: float = Field(ge=0)
    last_seen_at: float = Field(ge=0)
    title: str | None = None


def parse_reports(entries: object) -> list[PullRequestReport]:
    """Return the well-formed entries of a reported ``prs`` list; others are skipped.

    :param entries: The ``prs`` of a ``session.github.info`` payload or an
        ``external_pull_requests`` event.
    """
    if not isinstance(entries, list):
        return []
    reports: list[PullRequestReport] = []
    for entry in entries[:_MAX_REPORTED_PRS]:
        try:
            parsed = _ReportedPullRequest.model_validate(entry)
        except ValidationError:
            _logger.debug("Skipping a malformed reported pull request", exc_info=True)
            continue
        fields = parsed.model_dump()
        if fields["relationship"] not in _RELATIONSHIPS:
            fields["relationship"] = "worked_on"
        reports.append(PullRequestReport(**fields))
    return reports


def fetched_state(info: Mapping[str, Any]) -> FetchedState | None:
    """Read the selected PR's state, draft flag and title from a host payload.

    The body, checks, comments, changed files and diff stay with the host.

    :param info: A ``session.github.info`` payload from a runner or host.
    :returns: The fetch, or ``None`` when the payload carries no PR state.
    """
    selected, pr = info.get("selected_pr_url"), info.get("pr")
    if not isinstance(selected, str) or not isinstance(pr, dict):
        return None
    state, number, title = pr.get("state"), pr.get("number"), pr.get("title")
    if not isinstance(state, str) or not isinstance(number, int):
        return None
    return FetchedState(
        url=selected,
        number=number,
        state=state,
        is_draft=pr.get("is_draft") is True,
        title=title if isinstance(title, str) else None,
    )


def listed_states(entries: object) -> list[FetchedState]:
    """Read the states a host looked up for listed PRs while it refreshed their titles.

    Hosts that look up only titles leave ``state`` out of the entries, so this is empty.

    :param entries: The ``prs`` of a ``session.github.info`` payload.
    """
    if not isinstance(entries, list):
        return []
    states: list[FetchedState] = []
    for entry in entries[:_MAX_REPORTED_PRS]:
        if not isinstance(entry, dict):
            continue
        url, number, state, title = (
            entry.get("url"),
            entry.get("number"),
            entry.get("state"),
            entry.get("title"),
        )
        if isinstance(url, str) and isinstance(number, int) and isinstance(state, str):
            states.append(
                FetchedState(
                    url=url,
                    number=number,
                    state=state,
                    is_draft=entry.get("is_draft") is True,
                    title=title if isinstance(title, str) else None,
                )
            )
    return states


def ingest_info(
    store: SessionPullRequestStore,
    session_id: str,
    info: Mapping[str, Any],
    *,
    requested_at: float,
) -> SessionPullRequests | None:
    """Merge a host payload's PRs and the states it fetched into the store.

    :param store: The server's PR store.
    :param session_id: The session the payload describes.
    :param info: A ``session.github.info`` payload from a runner or host.
    :param requested_at: Epoch seconds the server sent the request it answers,
        which orders it against other fetches.
    :returns: The session's PRs afterwards, or ``None`` when the session does not exist.
    """
    return store.apply_report(
        session_id,
        parse_reports(info.get("prs")),
        # The selected PR's full read wins over its listed entry from the same response.
        fetched=[
            *listed_states(info.get("prs")),
            # A summary read carries the other tracked PRs' states apart from ``prs``.
            *listed_states(info.get("pr_states")),
            *([selected] if (selected := fetched_state(info)) is not None else []),
        ],
        requested_at=requested_at,
        complete=info.get("tracking_available") is True and isinstance(info.get("prs"), list),
    )


class NotAssociatedError(Exception):
    """The request names a PR the session does not link."""


def vouch(stored: SessionPullRequests | None, pr_url: object) -> dict[str, Any]:
    """Return the request params that vouch for the PR a request targets.

    Until the server has imported a session's PRs, the host's own list decides,
    so nothing is added.

    :param stored: The session's PRs, or ``None`` without PR storage.
    :param pr_url: The PR the request names, if any.
    :raises NotAssociatedError: The request names a PR the session does not link.
    """
    if stored is None or not stored.synced:
        return {}
    if isinstance(pr_url, str) and pr_url:
        if stored.get(pr_url) is None:
            raise NotAssociatedError("This pull request is not associated with the session")
        return {"server_tracked": True}
    if stored.entries:
        return {"server_tracked": True, "default_pr_url": stored.entries[0].url}
    return {}


def entry_payload(entry: StoredPullRequest) -> dict[str, Any]:
    """Serialize a stored PR in the shape of a ``session.github.info`` ``prs`` entry.

    :param entry: A PR from the store.
    """
    return {
        "url": entry.url,
        "provider": entry.provider,
        "host": entry.host,
        "repository": entry.repository,
        "number": entry.number,
        "relationship": entry.relationship,
        "first_seen_at": entry.first_seen_at,
        "last_seen_at": entry.last_seen_at,
        "title": entry.title,
        "provider_display": provider_display(entry.provider),
        "state": entry.state,
        "is_draft": entry.is_draft,
        "state_checked_at": entry.state_checked_at,
    }


def answer(info: dict[str, Any], stored: SessionPullRequests | None) -> dict[str, Any]:
    """Replace a host payload's PR list with the server's.

    Once the session is synced, a selection the server doesn't link (an unlinked
    PR an older host still selects, or one the session had no room for) is dropped.

    :param info: A ``session.github.info`` payload already passed to :func:`ingest_info`.
    :param stored: The session's PRs afterwards.
    :returns: ``info`` with ``prs`` from the server, or unchanged for a host that
        does not track session PRs.
    """
    if "prs" not in info or stored is None:
        return info
    updated = {**info, "prs": [entry_payload(entry) for entry in stored.entries]}
    selected = updated.get("selected_pr_url")
    if stored.synced and isinstance(selected, str) and stored.get(selected) is None:
        updated.pop("selected_pr_url")
        updated["pr"] = None
    return updated


def list_page(page: PullRequestPage) -> SessionPullRequestList:
    """Serialize a page of stored PRs for ``GET /v1/sessions/{id}/pull-requests``."""
    data = [SessionPullRequest(**entry_payload(entry)) for entry in page.entries]
    return SessionPullRequestList(
        data=data,
        first_id=data[0].url if data else None,
        last_id=data[-1].url if data else None,
        has_more=page.has_more,
        synced=page.synced,
    )


def primary_summary(entry: StoredPullRequest) -> dict[str, Any]:
    """Serialize a session's first PR for its ``SessionListItem``.

    :param entry: The session's first PR in display order.
    """
    return {
        "url": entry.url,
        "provider": entry.provider,
        "provider_display": provider_display(entry.provider),
        "repository": entry.repository,
        "number": entry.number,
        "title": entry.title,
        "state": entry.state,
        "is_draft": entry.is_draft,
        "state_checked_at": entry.state_checked_at,
    }


def needs_refresh(summary: SessionSummary, *, now: float) -> bool:
    """Whether a listed session should be refreshed from its runner or host.

    True until the session is imported, and while its first PR is open (or its
    state unknown) and older than :data:`FRESHNESS_S`. Merged and closed PRs
    refresh only with the session's own reads and turns.
    """
    if not summary.synced:
        return True
    primary = summary.primary
    if primary is None or primary.state not in (None, "OPEN"):
        return False
    checked = primary.state_checked_at
    return checked is None or now - checked >= FRESHNESS_S


def has_stale_state(stored: SessionPullRequests, *, now: float) -> bool:
    """Whether any of a session's PRs is open, or of unknown state, as of :data:`FRESHNESS_S` ago.

    Unlike :func:`needs_refresh`, which looks only at the first PR, this covers
    every PR, for surfaces that show them all.
    """
    if not stored.synced:
        return True
    return any(
        entry.state in (None, "OPEN")
        and (entry.state_checked_at is None or now - entry.state_checked_at >= FRESHNESS_S)
        for entry in stored.entries
    )


def run_pull_requests(
    run_id: str, stored: SessionPullRequests, *, created_session: bool
) -> list[StoredPullRequest]:
    """Pick the PRs one automation run created or worked on from its session's PRs.

    A run gets the PRs the server first stored while the session's turn belonged
    to it (:attr:`StoredPullRequest.run_id`), however long its agent worked
    after the prompt was delivered. PRs first seen outside any run, such as from
    chat between runs, belong to none. PRs with no recorded run, ones the user
    linked or stored before runs were recorded, go to the run that created the
    session. Branch-inferred PRs are left out, since being checked out on a
    branch is not work on its PR, unless one is the run's only PR: that is most
    likely the run's own branch.

    :param run_id: The run.
    :param stored: Its session's PRs.
    :param created_session: Whether the run created the session.
    :returns: The run's PRs, created ones first, then in the order they were first seen.
    """
    picked = [
        entry
        for entry in stored.entries
        if entry.run_id == run_id or (not entry.run_recorded and created_session)
    ]
    explicit = [entry for entry in picked if entry.relationship != "inferred"]
    if not explicit and len(picked) == 1:
        explicit = picked
    return sorted(
        explicit, key=lambda entry: (entry.relationship != "created", entry.first_seen_at)
    )


def request_refresh(session_id: str) -> None:
    """Refresh a session's stored PRs in the background, at most once per :data:`FRESHNESS_S`."""
    if _installed is not None:
        _installed.request(session_id)


class PullRequestRefresher:
    """Refreshes sessions' stored PRs from their runner or host in the background.

    One per app, shut down with it. A turn end refreshes after a short delay
    unless a client read already covered the turn, and a turn that ends during
    a refresh gets one more. Listed sessions are refreshed at most once per
    :data:`FRESHNESS_S` each. Jobs run in a copy of the scheduling context, so
    workspace scoping holds, and at most ``concurrency`` run at once. Sessions
    are tracked by workspace and id, since session ids are unique only within
    a workspace.
    """

    def __init__(self, *, concurrency: int = 4, turn_end_delay_s: float = 5.0) -> None:
        """
        :param concurrency: The most refreshes that run at once.
        :param turn_end_delay_s: Seconds to wait after a turn ends before refreshing.
        """
        self._refresh: Callable[[str], Awaitable[None]] | None = None
        self._refresh_listed: Callable[[str], Awaitable[None]] | None = None
        self._semaphore = asyncio.Semaphore(concurrency)
        self._delay_s = turn_end_delay_s
        # Sessions with a turn no read has covered yet, by when that turn ended.
        self._turn_ended: dict[tuple[int, str], float] = {}
        # Sessions whose next listed refresh must be a full read, by when the need arose: a
        # turn-end refresh did not cover the turn, or a full read's discovery did not finish.
        self._uncovered: dict[tuple[int, str], float] = {}
        # Attempt-time order lets cleanup stop at the first fresh session.
        self._attempted: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._expired_attempts_since_compaction = 0
        self._running: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._closed = False

    def bind(
        self,
        refresh: Callable[[str], Awaitable[None]],
        listed: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        """Set how one session is refreshed; failures are logged.

        :param refresh: Reads the session's PR info from its runner or host and stores it.
        :param listed: Refreshes a listed session's stored PR state; ``refresh``
            serves when unset. Lists show only the state, draft flag and title, so
            they need not pay for a full read.
        """
        self._refresh = refresh
        self._refresh_listed = listed

    def turn_ended(self, session_id: str) -> None:
        """Refresh after a turn ends; a no-op outside an event loop."""
        if self._refresh is None or self._closed:
            return
        key = (current_workspace_id(), session_id)
        self._turn_ended[key] = time.time()
        self._start(key, refresh_now=False)

    def note_read(self, session_id: str, requested_at: float) -> None:
        """Mark a session's ended turn as covered by a read sent after it ended."""
        key = (current_workspace_id(), session_id)
        ended = self._turn_ended.get(key)
        if ended is not None and requested_at >= ended:
            del self._turn_ended[key]
        uncovered = self._uncovered.get(key)
        if uncovered is not None and requested_at >= uncovered:
            del self._uncovered[key]

    def note_incomplete_read(self, session_id: str, requested_at: float) -> None:
        """Keep listed refreshes full reads, which retry discovery, until one finishes it.

        :param requested_at: Epoch seconds the incomplete read was sent; a later read clears it.
        """
        self._mark_uncovered((current_workspace_id(), session_id), requested_at)

    def _mark_uncovered(self, key: tuple[int, str], since: float) -> None:
        if key not in self._uncovered and len(self._uncovered) >= _ATTEMPTS_MAX:
            del self._uncovered[next(iter(self._uncovered))]
        self._uncovered[key] = max(since, self._uncovered.get(key, since))

    def request(self, session_id: str) -> None:
        """Refresh a listed session that needs it, at most once per :data:`FRESHNESS_S`."""
        key = (current_workspace_id(), session_id)
        if self._refresh is None or self._closed or key in self._running:
            return
        now = time.monotonic()
        last = self._attempted.get(key)
        if last is not None and now - last < FRESHNESS_S:
            return
        if len(self._attempted) >= _ATTEMPTS_MAX:
            previous_size = len(self._attempted)
            if now - next(reversed(self._attempted.values())) >= FRESHNESS_S:
                self._attempted.clear()
                self._expired_attempts_since_compaction = 0
            else:
                while self._attempted:
                    oldest = next(iter(self._attempted.values()))
                    if now - oldest < FRESHNESS_S:
                        break
                    self._attempted.popitem(last=False)
                self._expired_attempts_since_compaction += previous_size - len(self._attempted)
                # Accumulated removals pay for copying survivors and release peak capacity.
                if self._expired_attempts_since_compaction >= len(self._attempted):
                    self._attempted = OrderedDict(self._attempted)
                    self._expired_attempts_since_compaction = 0
        self._attempted[key] = now
        self._attempted.move_to_end(key)
        self._start(key, refresh_now=True)

    def _start(self, key: tuple[int, str], *, refresh_now: bool) -> None:
        if key in self._running:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._running[key] = loop.create_task(self._run(key, refresh_now))

    async def _run(self, key: tuple[int, str], refresh_now: bool) -> None:
        session_id = key[1]
        try:
            if refresh_now:
                await self._refresh_once(session_id, listed=key not in self._uncovered)
            while key in self._turn_ended:
                await asyncio.sleep(self._delay_s)
                ended = self._turn_ended.get(key)
                if ended is None:
                    break
                await self._refresh_once(session_id)
                # A read that covers the turn clears it through note_read; a newer turn
                # ending meanwhile replaces it and keeps the loop going.
                if self._turn_ended.get(key) == ended:
                    del self._turn_ended[key]
                    self._mark_uncovered(key, ended)
        finally:
            self._running.pop(key, None)

    async def _refresh_once(self, session_id: str, *, listed: bool = False) -> None:
        assert self._refresh is not None
        refresh = (self._refresh_listed if listed else None) or self._refresh
        async with self._semaphore:
            try:
                await refresh(session_id)
            except Exception:
                _logger.debug("Pull request refresh failed", exc_info=True)

    async def aclose(self) -> None:
        """Cancel running refreshes; later requests are ignored."""
        self._closed = True
        tasks = list(self._running.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# The app's refresher, for turn ends published outside a request.
_installed: PullRequestRefresher | None = None


def install_refresher(refresher: PullRequestRefresher | None) -> None:
    """Make ``refresher`` the one :func:`notify_turn_end` uses; ``None`` uninstalls it."""
    global _installed
    _installed = refresher


def notify_turn_end(session_id: str) -> None:
    """Refresh a session's stored PRs after its turn ended."""
    if _installed is not None:
        _installed.turn_ended(session_id)
