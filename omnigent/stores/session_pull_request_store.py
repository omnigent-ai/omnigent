"""Persistent store of the pull requests linked to each session.

The server owns which PRs belong to a session. Runners and hosts report the
PRs they discover and the states they fetch; this store keeps them in one JSON
document on the session's metadata row
(``omnigent_conversation_metadata.pull_requests``), so the Pull Requests tab
can list them while the host is offline. Reports merge idempotently, and a
report that changes nothing does not write. Unlinking drops the PR and
remembers the unlink, so later reports cannot link it again.

The document has two parts with separate limits: membership (each PR's
identity and the unlinks), which is checked when a PR is added, and cached
details (titles, states), which are trimmed first when the document outgrows
its byte budget. Refreshing details never removes a link.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal, cast

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Select, select, update
from sqlalchemy.orm import Session

from omnigent.db import compression
from omnigent.db.db_models import (
    SqlConversationLabel,
    SqlConversationMetadata,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_conversation_engine,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    now_epoch_us,
    release_shared_read_session,
    run_write_transaction,
)
from omnigent.server.feature_flags import (
    bounded_store_reads_enabled,
    bounded_store_reads_p1_enabled,
)
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

Relationship = Literal["created", "worked_on", "attached", "inferred"]

MAX_PRS_PER_SESSION = 50
MAX_UNLINKS_PER_SESSION = 50
# Below the 16,384-byte limit on a stored column value, after compression.
_MAX_STORED_BYTES = 16_000
# Identities and unlinks alone; titles and states fill the rest.
_MAX_MEMBERSHIP_BYTES = 12_000
# Headroom for compression framing on incompressible text.
_FRAMING_BYTES = 32
# Primary-key IN-list bounds for bounded summaries and initial_run_ids reads.
# Cloudflare D1 caps a single statement at 100 binds:
# - summaries: workspace_id + <=99 ids = 100
# - initial_run_ids: workspace_id + key + <=98 ids = 100
_PR_SUMMARIES_CHUNK_SIZE = 200
_PR_SUMMARIES_D1_CHUNK_SIZE = 99
_INITIAL_RUN_IDS_CHUNK_SIZE = 200
_INITIAL_RUN_IDS_D1_CHUNK_SIZE = 98


def _pr_summaries_chunk_size(dialect_name: str) -> int:
    """Return the primary-key IN-list cap for *dialect_name*."""
    if dialect_name == "cloudflare_d1":
        return min(_PR_SUMMARIES_CHUNK_SIZE, _PR_SUMMARIES_D1_CHUNK_SIZE)
    return _PR_SUMMARIES_CHUNK_SIZE


def _initial_run_ids_chunk_size(dialect_name: str) -> int:
    """Return the primary-key IN-list cap for ``initial_run_ids`` on *dialect_name*."""
    if dialect_name == "cloudflare_d1":
        return min(_INITIAL_RUN_IDS_CHUNK_SIZE, _INITIAL_RUN_IDS_D1_CHUNK_SIZE)
    return _INITIAL_RUN_IDS_CHUNK_SIZE


# A stronger relationship survives any later report; "created" is never downgraded.
_RELATIONSHIP_RANK: dict[str, int] = {"inferred": 0, "worked_on": 1, "attached": 2, "created": 3}
_STATES = frozenset({"OPEN", "CLOSED", "MERGED"})
# GitHub's own limit on a PR title.
_TITLE_MAX = 256
# Hosts re-report the branch PR on every poll; coarser steps keep those polls read-only.
_SEEN_STEP_S = 60.0
_STATE_REFRESH_S = 60.0
_WATERMARKS_MAX = 10_000


class SessionPullRequestLimitError(Exception):
    """The session cannot link another pull request."""


class UnreadablePullRequestsError(Exception):
    """The stored document cannot be read, so it is left unchanged."""


class _RunNotRead(Exception):
    """A write needs the run label, which was not read before its transaction began."""


@dataclass(frozen=True)
class PullRequestReport:
    """One PR as a runner or host describes it; times are epoch seconds.

    :ivar url: Canonical PR URL, as the host's git provider normalized it.
    :ivar provider: Git provider id, e.g. ``"github"``.
    :ivar host: Forge host, e.g. ``"github.com"``.
    :ivar repository: Base repository, e.g. ``"owner/repo"``.
    :ivar number: The PR number.
    :ivar relationship: How the PR joined the session.
    :ivar first_seen_at: When the PR was first observed.
    :ivar last_seen_at: When the PR was last observed.
    :ivar title: The host's latest title, or ``None`` when it has none.
    """

    url: str
    provider: str
    host: str
    repository: str
    number: int
    relationship: Relationship
    first_seen_at: float
    last_seen_at: float
    title: str | None = None


@dataclass(frozen=True)
class StoredPullRequest(PullRequestReport):
    """A linked PR with the last state its host fetched.

    :ivar state: ``"OPEN"``, ``"CLOSED"`` or ``"MERGED"``, or ``None`` until fetched.
    :ivar is_draft: Whether the PR was a draft at that fetch.
    :ivar state_checked_at: Epoch seconds of that fetch's request, or ``None``.
    :ivar run_id: The scheduled-task run whose turn the session was in when the
        server first stored the PR, or ``None``.
    :ivar run_recorded: Whether the server recorded ``run_id`` when it first stored
        the PR, so ``None`` there means the PR was first seen outside any run.
        False for a PR the user linked and for PRs stored before runs were recorded.
    """

    state: str | None = None
    is_draft: bool = False
    state_checked_at: float | None = None
    run_id: str | None = None
    run_recorded: bool = False


@dataclass(frozen=True)
class FetchedState:
    """The state a host fetched for one PR.

    :ivar url: The PR the request named.
    :ivar number: The number of the PR the host described; a branch PR that the
        request did not name is not applied to it.
    :ivar state: ``"OPEN"``, ``"CLOSED"`` or ``"MERGED"``.
    :ivar is_draft: Whether the PR is a draft.
    :ivar title: The fetched title, or ``None`` to keep the stored one.
    """

    url: str
    number: int
    state: str
    is_draft: bool
    title: str | None = None


@dataclass(frozen=True)
class SessionPullRequests:
    """A session's linked PRs in display order.

    :ivar entries: The linked PRs, explicit ones newest first, then inferred ones oldest first.
    :ivar synced: Whether the server has imported the session's PRs from its host. Until
        then the list may be incomplete, so the host's own list still decides.
    """

    entries: list[StoredPullRequest]
    synced: bool

    def get(self, url: str) -> StoredPullRequest | None:
        """Return the linked PR with ``url``, or ``None``."""
        return next((entry for entry in self.entries if entry.url == url), None)


@dataclass(frozen=True)
class PullRequestPage:
    """One page of a session's linked PRs in display order.

    :ivar entries: The PRs on this page.
    :ivar has_more: Whether PRs follow the last one.
    :ivar synced: As in :class:`SessionPullRequests`.
    """

    entries: list[StoredPullRequest]
    has_more: bool
    synced: bool


@dataclass(frozen=True)
class SessionSummary:
    """What list surfaces show for one session.

    :ivar primary: The first linked PR, or ``None``.
    :ivar synced: As in :class:`SessionPullRequests`.
    :ivar additional_numbers: The other linked PR numbers, in display order.
    """

    primary: StoredPullRequest | None
    synced: bool
    additional_numbers: tuple[int, ...] = ()


@dataclass(frozen=True)
class _Unlink:
    url: str
    unlinked_at: float


@dataclass(frozen=True)
class _Document:
    synced_at: float | None = None
    prs: tuple[StoredPullRequest, ...] = ()
    # Oldest first.
    unlinked: tuple[_Unlink, ...] = ()
    # The run whose turn a person interrupted by writing to the session; PRs first
    # seen after that are not the run's, even while its label stays on the session.
    ended_run_id: str | None = None


_DOCUMENT = TypeAdapter(_Document)


def _decode(text: str | None) -> _Document:
    """Parse a stored document; unknown relationships from newer servers read as ``worked_on``.

    :raises UnreadablePullRequestsError: The document cannot be read.
    """
    if text is None:
        return _Document()
    try:
        raw = json.loads(text)
        for entry in raw.get("prs", []):
            if isinstance(entry, dict) and entry.get("relationship") not in _RELATIONSHIP_RANK:
                entry["relationship"] = "worked_on"
        return _DOCUMENT.validate_python(raw)
    except (ValueError, AttributeError, TypeError, ValidationError) as exc:
        raise UnreadablePullRequestsError("Unreadable session pull request document") from exc


def _encode(document: _Document) -> str:
    return _DOCUMENT.dump_json(document).decode()


def _fits(document: _Document, limit: int) -> bool:
    """Whether ``document`` stores in at most ``limit`` bytes once compressed."""
    text = _encode(document)
    if len(text.encode()) + _FRAMING_BYTES <= limit:
        return True
    return len(compression.encode(text) or b"") <= limit


def _membership(document: _Document) -> _Document:
    """The document without cached details."""
    return replace(
        document,
        prs=tuple(
            replace(pr, title=None, state=None, is_draft=False, state_checked_at=None)
            for pr in document.prs
        ),
    )


def _fit(document: _Document) -> _Document:
    """Drop cached details, last PRs first, until the document can be stored.

    Membership alone always fits, because additions are checked against
    :data:`_MAX_MEMBERSHIP_BYTES`.
    """
    prs = list(document.prs)
    index = len(prs) - 1
    while not _fits(replace(document, prs=tuple(prs)), _MAX_STORED_BYTES) and index >= 0:
        pr = prs[index]
        if pr.title is not None:
            prs[index] = replace(pr, title=None)
        else:
            prs[index] = replace(pr, state=None, is_draft=False, state_checked_at=None)
            index -= 1
    return replace(document, prs=tuple(prs))


def _clean_title(title: str | None) -> str | None:
    return title.strip()[:_TITLE_MAX] if title and title.strip() else None


def _display_order(prs: Iterable[StoredPullRequest]) -> tuple[StoredPullRequest, ...]:
    """Explicit PRs newest first, then inferred PRs oldest first."""

    def key(pr: StoredPullRequest) -> tuple[bool, float, str]:
        inferred = pr.relationship == "inferred"
        return inferred, pr.first_seen_at if inferred else -pr.last_seen_at, pr.url

    return tuple(sorted(prs, key=key))


def _new_entry(
    report: PullRequestReport, run_id: str | None = None, *, run_recorded: bool = False
) -> StoredPullRequest:
    return StoredPullRequest(
        **{**asdict(report), "title": _clean_title(report.title)},
        run_id=run_id,
        run_recorded=run_recorded,
    )


def _merge(
    entry: StoredPullRequest, report: PullRequestReport, requested_at: float | None
) -> StoredPullRequest:
    """Fold a report into a linked PR."""
    relationship = entry.relationship
    if _RELATIONSHIP_RANK[report.relationship] > _RELATIONSHIP_RANK[relationship]:
        relationship = report.relationship
    last_seen = entry.last_seen_at
    if report.last_seen_at >= last_seen + _SEEN_STEP_S:
        last_seen = report.last_seen_at
    title = _clean_title(report.title)
    # A response requested before the last full fetch carries an older title.
    fresh = (
        requested_at is None
        or entry.state_checked_at is None
        or requested_at >= entry.state_checked_at
    )
    return replace(
        entry,
        relationship=relationship,
        first_seen_at=min(entry.first_seen_at, report.first_seen_at),
        last_seen_at=last_seen,
        title=title if title is not None and fresh else entry.title,
    )


def _add(
    document: _Document,
    entries: dict[str, StoredPullRequest],
    report: PullRequestReport,
    run_id: str | None = None,
    *,
    run_recorded: bool = False,
) -> bool:
    """Add a new member if the session has room for it; ``entries`` is updated in place."""
    if len(entries) >= MAX_PRS_PER_SESSION:
        return False
    candidate = {**entries, report.url: _new_entry(report, run_id, run_recorded=run_recorded)}
    membership = _membership(replace(document, prs=_display_order(candidate.values())))
    if not _fits(membership, _MAX_MEMBERSHIP_BYTES):
        return False
    entries[report.url] = candidate[report.url]
    return True


def _merge_reports(
    document: _Document,
    reports: Sequence[PullRequestReport],
    requested_at: float | None,
    run_id_for: Callable[[], str | None],
) -> _Document:
    """Merge reports; a newly added PR records the run it was first seen in.

    ``run_id_for`` is called only when a report adds a PR. A run whose turn a
    person interrupted (``document.ended_run_id``) records none.
    """
    unlinked = {unlink.url for unlink in document.unlinked}
    entries = {pr.url: pr for pr in document.prs}
    for report in reports:
        if report.url in entries:
            entries[report.url] = _merge(entries[report.url], report, requested_at)
        elif report.url not in unlinked and not _add(
            document, entries, report, _new_pr_run_id(document, run_id_for), run_recorded=True
        ):
            _logger.debug("A session's pull request list is full; ignoring a reported PR")
    return replace(document, prs=_display_order(entries.values()))


def _new_pr_run_id(document: _Document, run_id_for: Callable[[], str | None]) -> str | None:
    run_id = run_id_for()
    return None if run_id == document.ended_run_id else run_id


def _apply_fetch(document: _Document, fetched: FetchedState, checked_at: float) -> _Document:
    title = _clean_title(fetched.title)

    def refresh(entry: StoredPullRequest) -> StoredPullRequest:
        if entry.url != fetched.url:
            return entry
        changed = (entry.state, entry.is_draft) != (fetched.state, fetched.is_draft) or (
            title is not None and title != entry.title
        )
        stale = (
            entry.state_checked_at is None
            or checked_at - entry.state_checked_at >= _STATE_REFRESH_S
        )
        if not (changed or stale):
            return entry
        return replace(
            entry,
            state=fetched.state,
            is_draft=fetched.is_draft,
            state_checked_at=checked_at,
            title=title or entry.title,
        )

    return replace(document, prs=tuple(refresh(pr) for pr in document.prs))


def _result(document: _Document) -> SessionPullRequests:
    return SessionPullRequests(entries=list(document.prs), synced=document.synced_at is not None)


class _Watermarks:
    """The newest fetch each session's PR answered in this process, including unwritten ones.

    A response is ingested by the process that sent its request, so this orders
    every response the process sees, while unchanged ones still skip the write.
    """

    def __init__(self) -> None:
        self._seen: OrderedDict[tuple[int, str, str], float] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[int, str, str]) -> float:
        with self._lock:
            return self._seen.get(key, 0.0)

    def advance(self, key: tuple[int, str, str], checked_at: float) -> None:
        with self._lock:
            if checked_at > self._seen.get(key, 0.0):
                self._seen[key] = checked_at
            self._seen.move_to_end(key)
            while len(self._seen) > _WATERMARKS_MAX:
                self._seen.popitem(last=False)


class SessionPullRequestStore:
    """SQLAlchemy-backed store of the pull requests linked to each session."""

    def __init__(
        self, storage_location: str, conversation_storage_location: str | None = None
    ) -> None:
        """Open the store.

        :param storage_location: SQLAlchemy URI of the database holding
            ``omnigent_conversation_metadata``, e.g. ``"sqlite:///omnigent.db"``.
        :param conversation_storage_location: SQLAlchemy URI of the database holding
            ``conversation_labels``, when it is not ``storage_location``.
        """
        self.storage_location = storage_location
        engine = get_or_create_engine(storage_location)
        self._engine = engine
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.session_pull_request_store"
        )
        self._unshared_session = make_named_managed_session_maker(
            engine,
            query_name_prefix="omnigent.session_pull_request_store",
            reuse_shared_reads=False,
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.session_pull_request_store", immediate=True
        )
        # Run labels live with the conversations, which may be a separate database.
        label_uri = conversation_storage_location or storage_location
        label_engine = (
            engine
            if label_uri == storage_location
            else get_or_create_conversation_engine(label_uri)
        )
        self._label_engine = label_engine
        self._label_session = make_named_managed_session_maker(
            label_engine,
            query_name_prefix="omnigent.session_pull_request_store",
        )
        self._unshared_label_session = make_named_managed_session_maker(
            label_engine,
            query_name_prefix="omnigent.session_pull_request_store",
            reuse_shared_reads=False,
        )
        self._watermarks = _Watermarks()

    def _rows(self, conversation_ids: Sequence[str]) -> Select[tuple[str, str | None]]:
        return select(SqlConversationMetadata.id, SqlConversationMetadata.pull_requests).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id.in_(conversation_ids),
        )

    def _load(self, session: Session, conversation_id: str, *, lock: bool) -> _Document | None:
        """Read the session's document, or ``None`` when the session does not exist."""
        stmt = self._rows([conversation_id])
        row = session.execute(stmt.with_for_update() if lock else stmt).one_or_none()
        return None if row is None else _decode(row.pull_requests)

    def read(self, conversation_id: str) -> SessionPullRequests | None:
        """Return the session's linked PRs, or ``None`` when the session does not exist.

        An unreadable document reads as not synced, so the host's own list decides.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        """
        with self._session("get_session_pull_requests") as session:
            try:
                document = self._load(session, conversation_id, lock=False)
            except UnreadablePullRequestsError:
                _logger.warning("Unreadable session pull request document", exc_info=True)
                return SessionPullRequests(entries=[], synced=False)
        return None if document is None else _result(document)

    def _update(
        self,
        operation: str,
        conversation_id: str,
        change: Callable[[_Document], _Document],
        *,
        before_change: Callable[[_Document], None] | None = None,
    ) -> SessionPullRequests | None:
        """Apply ``change`` to the session's document, writing only when it changes it.

        :param before_change: Called with the document read outside the write
            transaction, before ``change`` first runs.
        :returns: The resulting PRs, or ``None`` when the session does not exist.
        :raises UnreadablePullRequestsError: The stored document cannot be read.
        """

        def apply(current: _Document) -> _Document:
            updated = change(current)
            return current if updated == current else _fit(updated)

        with self._session("get_session_pull_requests") as session:
            current = self._load(session, conversation_id, lock=False)
        if current is None:
            return None
        if before_change is not None:
            before_change(current)
        if apply(current) == current:
            return _result(current)

        def write(session: Session) -> _Document | None:
            current = self._load(session, conversation_id, lock=True)
            if current is None:
                return None
            updated = apply(current)
            if updated != current:
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                    )
                    .values(pull_requests=_encode(updated))
                )
            return updated

        written = cast(
            "_Document | None", run_write_transaction(self._session_immediate, operation, write)
        )
        return None if written is None else _result(written)

    def list_page(
        self, conversation_id: str, *, limit: int, after_url: str | None = None
    ) -> PullRequestPage:
        """Return a page of the session's linked PRs in display order.

        A session holds at most :data:`MAX_PRS_PER_SESSION` PRs, so the cursor
        is the previous page's last URL.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :param limit: The most PRs to return.
        :param after_url: The last PR of the previous page, or ``None`` for the first page.
        :raises LookupError: ``after_url`` is not linked to the session.
        """
        stored = self.read(conversation_id) or SessionPullRequests(entries=[], synced=False)
        start = 0
        if after_url is not None:
            start = next(
                (index + 1 for index, pr in enumerate(stored.entries) if pr.url == after_url), -1
            )
            if start < 0:
                raise LookupError(after_url)
        return PullRequestPage(
            entries=stored.entries[start : start + limit],
            has_more=len(stored.entries) > start + limit,
            synced=stored.synced,
        )

    def read_many(
        self, conversation_ids: Sequence[str], *, strict: bool = False
    ) -> dict[str, SessionPullRequests]:
        """Return each session's linked PRs in one query, as :meth:`read` returns one session's.

        :param conversation_ids: Sessions to read; ones without a metadata row are absent.
        :param strict: Raise for unreadable documents instead of returning unsynced entries.
        """
        if not conversation_ids:
            return {}
        stmt = self._rows(list(dict.fromkeys(conversation_ids)))
        with self._session("list_many_session_pull_requests") as session:
            rows = session.execute(stmt).all()
        result: dict[str, SessionPullRequests] = {}
        for row in rows:
            try:
                result[row.id] = _result(_decode(row.pull_requests))
            except UnreadablePullRequestsError:
                if strict:
                    raise
                _logger.warning("Unreadable session pull request document", exc_info=True)
                result[row.id] = SessionPullRequests(entries=[], synced=False)
        return result

    def summaries(self, conversation_ids: Sequence[str]) -> dict[str, SessionSummary]:
        """Return each session's PR summary in one query.

        :param conversation_ids: Sessions to summarize; ones without a metadata row are absent.
        """
        if not conversation_ids:
            return {}
        if bounded_store_reads_enabled():
            # Deduplicate DB-equivalent 16-byte UUID spellings (bare hex, dashed, conv_-prefixed)
            # while passing non-UUID and short-decoded strings through verbatim for legacy parity.
            canonical_ids: set[str] = set()
            passthrough_ids: list[str] = []
            for cid in dict.fromkeys(conversation_ids):
                parsed = parse_uuid(cid)
                if parsed is not None:
                    canonical_ids.add(parsed)
                else:
                    passthrough_ids.append(cid)
            query_ids = sorted(canonical_ids) + passthrough_ids
            chunk_size = _pr_summaries_chunk_size(self._engine.dialect.name)
            multi_chunk = len(query_ids) > chunk_size
            if multi_chunk:
                # Release any ambient shared_read_scope() checkout before opening sequential
                # per-chunk transactions so pool_size=1, max_overflow=0 never deadlocks.
                release_shared_read_session(self._engine)
            session_maker = self._unshared_session if multi_chunk else self._session
            rows = []
            for start in range(0, len(query_ids), chunk_size):
                chunk = query_ids[start : start + chunk_size]
                stmt = self._rows(chunk).with_hint(
                    SqlConversationMetadata, "FORCE INDEX (PRIMARY)", dialect_name="mysql"
                )
                with session_maker("list_session_pull_request_summaries") as session:
                    rows.extend(session.execute(stmt).all())
        else:
            stmt = self._rows(list(dict.fromkeys(conversation_ids)))
            with self._session("list_session_pull_request_summaries") as session:
                rows = session.execute(stmt).all()
        summaries: dict[str, SessionSummary] = {}
        for row in rows:
            try:
                document = _decode(row.pull_requests)
            except UnreadablePullRequestsError:
                _logger.warning("Unreadable session pull request document", exc_info=True)
                document = _Document()
            summaries[row.id] = SessionSummary(
                primary=document.prs[0] if document.prs else None,
                synced=document.synced_at is not None,
                additional_numbers=(
                    tuple(pr.number for pr in document.prs[1:]) if len(document.prs) > 1 else ()
                ),
            )
        return summaries

    def apply_report(
        self,
        conversation_id: str,
        reports: Sequence[PullRequestReport],
        *,
        fetched: FetchedState | Sequence[FetchedState] | None = None,
        requested_at: float | None = None,
        complete: bool = False,
    ) -> SessionPullRequests | None:
        """Merge what a runner or host reported, in one read and at most one write.

        Unlinked PRs are ignored, and a PR past the session's limits is not added.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :param reports: PRs as the runner's or host's registry describes them.
        :param fetched: The states the host fetched for the session's PRs, if any.
        :param requested_at: Epoch seconds the server sent the request the report
            answers, or ``None`` for a report the runner pushed. Orders fetches:
            one older than the newest seen is ignored.
        :param complete: Whether ``reports`` is the host's whole list, which
            marks the session synced.
        :returns: The resulting PRs, or ``None`` when the session does not exist.
        :raises UnreadablePullRequestsError: The stored document cannot be read.
        """
        unique = list({report.url: report for report in reports}.values())
        fetches = [fetched] if isinstance(fetched, FetchedState) else list(fetched or ())
        # Only a fetch the server requested is ordered; each against its own PR's fetches.
        checked_at = requested_at if requested_at is not None else 0.0
        accepted: list[tuple[FetchedState, tuple[int, str, str]]] = []
        for fetch in {fetch.url: fetch for fetch in fetches}.values():
            key = (current_workspace_id(), conversation_id, fetch.url)
            if (
                requested_at is not None
                and fetch.state in _STATES
                and checked_at >= self._watermarks.get(key)
            ):
                accepted.append((fetch, key))
        synced_at = time.time()

        # The run is read once, outside the write transaction, when a report will
        # first store a PR. A report racing a new run's start may name either run,
        # as the session's turn changes hands then too.
        run_ids: list[str | None] = []

        def read_run_for_new_prs(document: _Document) -> None:
            known = {pr.url for pr in document.prs} | {unlink.url for unlink in document.unlinked}
            if not run_ids and any(report.url not in known for report in unique):
                run_ids.append(self._current_run_id(conversation_id))

        def run_id_for_new_pr() -> str | None:
            # Only a document that changed after the outside read can add a PR here.
            if not run_ids:
                raise _RunNotRead()
            return run_ids[0]

        def change(document: _Document) -> _Document:
            updated = (
                _merge_reports(document, unique, requested_at, run_id_for_new_pr)
                if unique
                else document
            )
            if complete and updated.synced_at is None:
                updated = replace(updated, synced_at=synced_at)
            for fetch, _ in accepted:
                entry = next((pr for pr in updated.prs if pr.url == fetch.url), None)
                if (
                    entry is not None
                    and entry.number == fetch.number
                    and (entry.state_checked_at is None or checked_at >= entry.state_checked_at)
                ):
                    updated = _apply_fetch(updated, fetch, checked_at)
            return updated

        operation = "apply_session_pull_request_report"
        try:
            result = self._update(
                operation, conversation_id, change, before_change=read_run_for_new_prs
            )
        except _RunNotRead:
            # The document changed after the outside read and now adds a PR. Read the
            # run outside the transaction and retry, so no connection opens inside it.
            run_ids.append(self._current_run_id(conversation_id))
            result = self._update(
                operation, conversation_id, change, before_change=read_run_for_new_prs
            )
        for _, key in accepted:
            self._watermarks.advance(key, checked_at)
        return result

    def _current_run_id(self, conversation_id: str) -> str | None:
        """The scheduled-task run the session's current turn belongs to, if any.

        The run label is set when a run delivers its prompt and cleared when the
        user writes to the session, so chat between runs belongs to no run.
        """
        from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

        stmt = select(SqlConversationLabel.value).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
            SqlConversationLabel.key == SCHEDULED_TASK_RUN_LABEL_KEY,
        )
        with self._label_session("get_session_current_run") as session:
            value = session.execute(stmt.limit(1)).scalar_one_or_none()
        return value if isinstance(value, str) and value else None

    def end_run_turn(
        self, conversation_id: str, run_id: str, *, run_finished: bool = False
    ) -> bool:
        """Record that a person wrote to the session during ``run_id``'s turn.

        PRs first stored after this record no run until another run starts. Writes
        at most once per run. A prompt still being dispatched keeps its run: like
        :meth:`ConversationStore.clear_scheduled_run_label`, a pending stamp for
        ``run_id`` blocks this unless its run finished or the stamp is stale.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :param run_id: The run the session's label names.
        :param run_finished: Whether ``run_id`` reached a terminal state.
        :returns: Whether the turn ended.
        :raises UnreadablePullRequestsError: The stored document cannot be read.
        """
        from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS
        from omnigent.stores.conversation_store import SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX

        if not run_finished:
            stmt = select(SqlConversationLabel.updated_at).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key == SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_id,
            )
            with self._label_session("get_session_pending_run") as session:
                stamped_at = session.execute(stmt.limit(1)).scalar_one_or_none()
            if stamped_at is not None and stamped_at > now_epoch() - STALE_RUN_MAX_AGE_SECONDS:
                return False
        self._update(
            "end_session_pull_request_run_turn",
            conversation_id,
            lambda document: replace(document, ended_run_id=run_id),
        )
        return True

    def initial_run_ids(self, conversation_ids: Sequence[str]) -> dict[str, str]:
        """Return the run that created each session, for the sessions a run created.

        Reads only the initial-run label, at most one row per session.

        :param conversation_ids: Sessions to look up; an empty list reads nothing.
        """
        if not conversation_ids:
            return {}
        from omnigent.stores.conversation_store import SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY

        if bounded_store_reads_p1_enabled():
            # Deduplicate DB-equivalent 16-byte UUID spellings while passing non-UUID and
            # short-decoded strings through verbatim for legacy parity.
            canonical_ids: set[str] = set()
            passthrough_ids: list[str] = []
            for cid in dict.fromkeys(conversation_ids):
                parsed = parse_uuid(cid)
                if parsed is not None:
                    canonical_ids.add(parsed)
                else:
                    passthrough_ids.append(cid)
            query_ids = sorted(canonical_ids) + passthrough_ids
            chunk_size = _initial_run_ids_chunk_size(self._label_engine.dialect.name)
            multi_chunk = len(query_ids) > chunk_size
            if multi_chunk:
                # Release any ambient shared_read_scope() checkout on the label engine before
                # opening sequential per-chunk transactions so pool_size=1 never deadlocks.
                release_shared_read_session(self._label_engine)
            session_maker = self._unshared_label_session if multi_chunk else self._label_session
            workspace_id = current_workspace_id()
            result: dict[str, str] = {}
            for start in range(0, len(query_ids), chunk_size):
                chunk = query_ids[start : start + chunk_size]
                stmt = (
                    select(SqlConversationLabel.conversation_id, SqlConversationLabel.value)
                    .with_hint(SqlConversationLabel, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                    .where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id.in_(chunk),
                        SqlConversationLabel.key == SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
                    )
                )
                with session_maker("list_session_initial_runs") as session:
                    for conversation_id, value in session.execute(stmt).all():
                        if isinstance(value, str) and value:
                            result[conversation_id] = value
            return result

        stmt = select(SqlConversationLabel.conversation_id, SqlConversationLabel.value).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id.in_(list(dict.fromkeys(conversation_ids))),
            SqlConversationLabel.key == SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        )
        with self._label_session("list_session_initial_runs") as session:
            rows = session.execute(stmt).all()
        return {
            conversation_id: value
            for conversation_id, value in rows
            if isinstance(value, str) and value
        }

    def check_room(self, conversation_id: str, url: str) -> None:
        """Fail before a host links a PR the session has no room for.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :param url: The PR the user is linking, as they entered it.
        :raises SessionPullRequestLimitError: The session links too many PRs already.
        """
        stored = self.read(conversation_id)
        if stored is None or stored.get(url) is not None:
            return
        if len(stored.entries) >= MAX_PRS_PER_SESSION:
            raise SessionPullRequestLimitError(
                f"A session can link at most {MAX_PRS_PER_SESSION} pull requests"
            )

    def attach(
        self, conversation_id: str, report: PullRequestReport
    ) -> SessionPullRequests | None:
        """Link a PR the user chose, clearing an earlier unlink.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :param report: The PR as the host that verified it describes it.
        :returns: The resulting PRs, or ``None`` when the session does not exist.
        :raises SessionPullRequestLimitError: The session has no room for another PR.
        :raises UnreadablePullRequestsError: The stored document cannot be read.
        """
        attached = replace(report, relationship="attached")

        def change(document: _Document) -> _Document:
            entries = {pr.url: pr for pr in document.prs}
            unlinked = tuple(unlink for unlink in document.unlinked if unlink.url != report.url)
            document = replace(document, unlinked=unlinked)
            if report.url in entries:
                entries[report.url] = _merge(entries[report.url], attached, None)
            elif not _add(document, entries, attached):
                raise SessionPullRequestLimitError(
                    f"A session can link at most {MAX_PRS_PER_SESSION} pull requests"
                )
            return replace(document, prs=_display_order(entries.values()))

        return self._update("attach_session_pull_request", conversation_id, change)

    def remove(self, conversation_id: str, url: str) -> bool:
        """Unlink a PR, remembering it so later reports cannot link it again.

        The oldest unlinks are forgotten beyond :data:`MAX_UNLINKS_PER_SESSION`.

        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :param url: The linked PR's URL.
        :returns: Whether the PR was linked.
        :raises UnreadablePullRequestsError: The stored document cannot be read.
        """
        unlinked_at = now_epoch_us() / 1_000_000
        removed: list[bool] = []

        def change(document: _Document) -> _Document:
            removed[:] = [any(pr.url == url for pr in document.prs)]
            unlinked = [unlink for unlink in document.unlinked if unlink.url != url]
            unlinked.append(_Unlink(url=url, unlinked_at=unlinked_at))
            updated = replace(
                document,
                prs=tuple(pr for pr in document.prs if pr.url != url),
                unlinked=tuple(unlinked[-MAX_UNLINKS_PER_SESSION:]),
            )
            # Unlinks share the membership budget; the oldest give way first.
            while len(updated.unlinked) > 1 and not _fits(
                _membership(updated), _MAX_MEMBERSHIP_BYTES
            ):
                updated = replace(updated, unlinked=updated.unlinked[1:])
            return updated

        self._update("unlink_session_pull_request", conversation_id, change)
        return bool(removed and removed[0])
