"""Bounded, explicit merged-PR refreshes and caller-reported commit line counts."""

import asyncio
import hashlib
import json
import re
import secrets
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select

from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
from omnigent.db.db_models import (
    DEFAULT_WORKSPACE_ID,
    SqlConversationMetadata,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, seal
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import ResolvedAccess
from omnigent.errors import OmnigentError
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import (
    PAGE_MAX,
    BetaCapError,
    BetaRateLimitError,
    BetaRevisionConflictError,
    BetaStoreError,
    BetaValueTooLargeError,
    Doc,
    WorkerLease,
)
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.stages import DONE, project_stages
from omnigent.git_providers import EnvInstances, provider, resolve_pr_url
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
    effective_admin,
)
from omnigent.server.permissions import resolved_allows
from omnigent.server.session_pull_requests import open_store
from omnigent.stores.session_pull_request_store import (
    _RELATIONSHIP_RANK,
    UnreadablePullRequestsError,
)

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.ticket_store import TicketEvent
    from omnigent.stores.session_pull_request_store import SessionPullRequests, StoredPullRequest

#: Source limits per refresh. Reaching one refuses the rebuild instead of publishing
#: a count that silently leaves out sources.
SOURCE_MAX = 2_000
SESSION_PAGE_MAX = 500
EVENT_MAX = 10_000
LINE_STATS_BATCH_MAX = 50
TICKET_SAMPLE_MAX = 20
#: Reserve room for envelope framing and cipher metadata.
MERGED_PR_PAYLOAD_MAX_BYTES = 8_192
_PR_PATH = re.compile(
    r"^/[^/]+/[^/]+(?:/[^/]+)*/(?:pull|pulls|pullrequest|merge_requests|-/merge_requests)/"
    r"([0-9][^/]*)(?=/|$)"
)


class MergedPr(BaseModel):
    """A merged PR with bounded ticket attribution."""

    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1]
    url: str
    merged_at: int | None
    session_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None
    ticket_ids: list[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]] = Field(
        max_length=TICKET_SAMPLE_MAX,
        description="A sample of at most 20 ticket IDs, earliest by recorded move time, "
        "with ties ordered by ticket ID.",
    )
    ticket_count: int = Field(
        ge=0, description="The total number of qualifying tickets for this PR."
    )

    @model_validator(mode="after")
    def sample_is_within_total(self) -> "MergedPr":
        if self.ticket_count < len(self.ticket_ids):
            raise ValueError("The ticket sample cannot exceed the total")
        return self


class RefreshStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1]
    complete: bool
    building: bool = False
    started_at: int | None = None
    generation: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    refreshed_at: int | None = None
    count: int | None = Field(
        default=None,
        ge=0,
        description="Project-wide canonical PR total, including session-only rows withheld "
        "from this reader. Filtering items and session links does not change this aggregate.",
    )
    skipped_invalid_urls: int | None = Field(
        default=None, ge=0, description="Invalid URL references skipped during this refresh."
    )

    @model_validator(mode="after")
    def completion_has_metadata(self) -> "RefreshStatus":
        if self.complete and (self.refreshed_at is None or self.count is None):
            raise ValueError("A completed refresh needs its timestamp and count")
        return self


class MergedPrPage(BaseModel):
    items: list[MergedPr]
    next_cursor: str | None
    refresh: RefreshStatus | None
    unreadable: int


class _MergedPrCursor(BaseModel):
    """A server-side position. Only its slot and random nonce leave the server."""

    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1]
    endpoint: Literal["merged-prs"]
    project: str = Field(pattern=r"^[0-9a-f]{32}$")
    generation: str = Field(pattern=r"^[0-9a-f]{32}$")
    limit: int = Field(ge=1, le=PAGE_MAX)
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    after: str = Field(pattern=r"^(?:[0-9a-f]{2}){1,128}$")
    prev_nonce: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    prev_after: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{2}){1,128}$")
    written_at: int = Field(ge=0)

    @model_validator(mode="after")
    def previous_position_has_nonce(self) -> "_MergedPrCursor":
        if (self.prev_nonce is None) != (self.prev_after is None):
            raise ValueError("A previous nonce needs its previous position")
        prefix = (self.generation + ":").encode()
        if any(
            not bytes.fromhex(value).startswith(prefix)
            for value in (self.after, self.prev_after)
            if value is not None
        ):
            raise ValueError("A position must belong to the served generation")
        return self


def _parse_cursor(token: str) -> tuple[int, int, str]:
    match = re.fullmatch(r"m2\.([0-9]{5})\.([0-3])\.([0-9a-f]{32})", token)
    if match is None:
        raise BetaStoreError("Malformed merged PR cursor")
    return int(match[1]), int(match[2]), match[3]


def _cursor_key(user_id: str | None, slot: int, day: int) -> str:
    """Use the reserved local caller ID; agents share their user's slots."""
    caller = RESERVED_USER_LOCAL if user_id is None else user_id
    return hashlib.sha256(f"merged-prs\0{caller}\0{day}\0{slot}".encode()).hexdigest()[:32]


def _cursor_state(
    payload: dict[str, Any] | None, project: str, generation: str, limit: int, now: int
) -> _MergedPrCursor:
    try:
        state = _MergedPrCursor.model_validate(payload)
    except ValidationError as exc:
        raise BetaStoreError("Restart merged PR pagination from page 1") from exc
    if (
        state.project != project
        or state.generation != generation
        or state.limit != limit
        or not 0 <= now - state.written_at < 900
    ):
        raise BetaStoreError("Restart merged PR pagination from page 1")
    return state


def _start_cursor(
    store: Any,
    project: str,
    user_id: str | None,
    generation: str,
    limit: int,
    after: str,
    now: int,
) -> str:
    day = now // 86_400
    keys = [_cursor_key(user_id, slot, day) for slot in range(4)]
    docs = store.get_docs(project, "merged_prs_cursor", keys)

    def age(slot: int) -> int:
        try:
            return _MergedPrCursor.model_validate(docs[keys[slot]].payload).written_at
        except (KeyError, ValidationError):
            return -1

    existing = [slot for slot in range(4) if keys[slot] in docs]
    expired = sorted(
        (slot for slot in existing if now - age(slot) >= 900 or age(slot) < 0), key=age
    )
    unused = [slot for slot in range(4) if keys[slot] not in docs]
    live = sorted((slot for slot in existing if slot not in expired), key=age)
    state = _MergedPrCursor(
        v=1,
        endpoint="merged-prs",
        project=project,
        generation=generation,
        limit=limit,
        nonce=secrets.token_hex(16),
        after=after,
        written_at=now,
    )
    capped = False
    for slot in [*expired, *unused, *live]:
        if slot in existing:
            expected = docs[keys[slot]].payload.get("nonce")

            def change(
                current: dict[str, Any], expected_nonce: Any = expected
            ) -> dict[str, Any] | None:
                return state.model_dump() if current.get("nonce") == expected_nonce else None

            written = store.update_doc(project, "merged_prs_cursor", keys[slot], change)
        elif capped:
            continue
        else:
            try:
                written = store.put_doc(
                    project, "merged_prs_cursor", keys[slot], state.model_dump(), insert_only=True
                )
            except BetaCapError:
                capped = True
                continue
        if written:
            return f"m2.{day:05d}.{slot}.{state.nonce}"
    raise BetaRevisionConflictError("No room to continue this list right now; try again later")


def _advance_cursor(
    store: Any,
    project: str,
    user_id: str | None,
    day: int,
    slot: int,
    nonce: str,
    generation: str,
    limit: int,
    after: str,
    now: int,
) -> str:
    next_nonce = secrets.token_hex(16)
    winner: str | None = None

    def change(payload: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal winner
        state = _cursor_state(payload, project, generation, limit, now)
        if state.nonce == nonce:
            winner = next_nonce
            return {
                **payload,
                "prev_nonce": nonce,
                "prev_after": state.after,
                "nonce": next_nonce,
                "after": after,
                "written_at": now,
            }
        if state.prev_nonce == nonce and state.after == after:
            winner = state.nonce
            return None
        raise BetaStoreError("Restart merged PR pagination from page 1")

    changed = store.update_doc(
        project, "merged_prs_cursor", _cursor_key(user_id, slot, day), change
    )
    if winner is None or (not changed and winner == next_nonce):
        raise BetaStoreError("Restart merged PR pagination from page 1")
    return f"m2.{day:05d}.{slot}.{winner}"


def canonical_pr_url(url: str) -> str:
    """Normalize recognized forges, preserving repository case on other hosts."""
    match = re.fullmatch(r"(https?)://([^/?#]+)([^?#]*)(?:[?#].*)?", url.strip(), re.I)
    if match is None:
        raise BetaStoreError("A PR output must have an HTTP or HTTPS URL")
    try:
        authority = urlsplit(url.strip())
        if not authority.hostname:
            raise ValueError("A PR URL needs a hostname")
        # Accessing port validates both its numeric form and range.
        port = authority.port
        host = authority.hostname
        normalized_authority = f"[{host}]" if ":" in host else host
        if port is not None and port != (443 if authority.scheme == "https" else 80):
            normalized_authority += f":{port}"
    except ValueError as exc:
        raise BetaStoreError("A PR URL must have a valid hostname and port") from exc
    path = match[3]
    instances = EnvInstances()
    # Give providers the complete namespace before trying generic subpath removal.
    for trim_subpath in (False, True):
        if trim_subpath:
            pr = _PR_PATH.match(path)
            if pr is not None and re.fullmatch(r"[0-9]+", pr[1]) is None:
                raise BetaStoreError("A PR number must occupy a whole path segment")
            path = pr[0] if pr else path
        canonical = f"{authority.scheme}://{normalized_authority}{path.rstrip('/')}"
        parsed = resolve_pr_url(canonical, instances)
        # The resolver also accepts GitHub-style paths on unrecognized hosts.
        if parsed is not None:
            descriptor = provider(parsed.provider)
            if descriptor is not None and descriptor.matches_host(normalized_authority, instances):
                return parsed.url
    return canonical


def pr_key(url: str) -> str:
    """The registered opaque key; the URL itself stays in the encrypted payload."""
    return hashlib.sha256(canonical_pr_url(url).encode()).hexdigest()[:32]


def _ticket_events(
    runtime: "FactoryRuntime", project_id: str, ticket_id: str, remaining: int
) -> list["TicketEvent"]:
    events: list[TicketEvent] = []
    cursor = None
    for _ in range(EVENT_MAX // PAGE_MAX + 1):
        page = runtime.tickets.list_events(
            project_id, ticket_id, after=cursor, limit=min(PAGE_MAX, remaining - len(events) + 1)
        )
        events.extend(page.items)
        if len(events) > remaining:
            raise BetaCapError("PR source events per refresh", EVENT_MAX)
        cursor = page.next_cursor
        if cursor is None:
            return events
    raise BetaCapError("PR source events per refresh", EVENT_MAX)


def _session_claim(session_id: str, pr: "StoredPullRequest") -> tuple[int, float, str]:
    """Choose the global representative by relationship, first-seen time and session ID."""
    return -_RELATIONSHIP_RANK.get(pr.relationship, 0), pr.first_seen_at, session_id


def _session_items(
    linked_sessions: dict[str, "SessionPullRequests"], source_url: Callable[[str], str | None]
) -> dict[str, dict[str, Any]]:
    """Merge session sources by relationship, first-seen time, then session ID."""
    items: dict[str, dict[str, Any]] = {}
    claims: dict[str, tuple[int, float, str]] = {}
    for session_id, linked in linked_sessions.items():
        for pr in linked.entries:
            if pr.state != "MERGED":
                continue
            url = source_url(pr.url)
            if url is None:
                continue
            claim = _session_claim(session_id, pr)
            if url not in claims or claim < claims[url]:
                claims[url] = claim
                items[url] = {
                    "v": 1,
                    "url": url,
                    "merged_at": None,
                    "session_id": session_id,
                    "ticket_ids": [],
                    "ticket_count": 0,
                }
    return items


def derive(
    runtime: "FactoryRuntime", project: "Project", *, diagnostics: dict[str, int] | None = None
) -> dict[str, dict[str, Any]]:
    """Read bounded project sources and return one encrypted payload per canonical URL.

    Sessions count when MERGED; missing merge dates stay unknown unless a completed
    ticket supplies one. Only tickets in a done end stage count, dated by their latest
    recorded move into that stage. Keep the earliest 20 ticket IDs by move time, with
    ticket-ID ties, and the full ticket count.

    Choose the strongest source globally, then filter for the reader. A session-only
    PR is omitted when its representative is unreadable, even if a weaker readable
    claim exists. A ticket-backed PR remains visible with a null session ID. Reads
    do not select from a union of readable claims. Filtering changes items and session
    links, not refresh.count: that is the project-wide canonical PR total, including
    session-only rows withheld from this reader.
    """
    prs = open_store(runtime.conversation_store)
    if prs is None:
        raise BetaStoreError("Session PR storage is unavailable")
    session_db = make_named_managed_session_maker(
        get_or_create_engine(prs.storage_location),
        query_name_prefix="omnigent.factory.beta.pr_metrics",
    )
    session_ids: list[str] = []
    after = None
    while len(session_ids) < SOURCE_MAX + 1:
        limit = min(SESSION_PAGE_MAX, SOURCE_MAX + 1 - len(session_ids))
        query = (
            select(SqlConversationMetadata.id)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.project_id == project.id,
            )
            .order_by(SqlConversationMetadata.id)
            .limit(limit)
        )
        if after is not None:
            query = query.where(SqlConversationMetadata.id > after)
        with session_db("read_project_session_ids") as session:
            session_page = list(session.scalars(query))
        session_ids.extend(session_page)
        if len(session_page) < limit:
            break
        after = session_page[-1]
    if len(session_ids) > SOURCE_MAX:
        raise BetaCapError("PR source sessions per refresh", SOURCE_MAX)
    skipped_invalid_urls = 0
    # Reserve serialized space for every bounded attribution field, including the
    # longest signed timestamp, so later ticket attribution cannot overflow a row.
    metadata_size = len(
        json.dumps(
            {
                "v": 1,
                "url": "",
                "merged_at": -(2**63),
                "session_id": "0" * 32,
                "ticket_ids": ["0" * 32] * TICKET_SAMPLE_MAX,
                "ticket_count": SOURCE_MAX,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )

    def source_url(value: object) -> str | None:
        nonlocal skipped_invalid_urls
        if isinstance(value, str):
            try:
                normalized = canonical_pr_url(value)
                # The empty URL's quotes are already counted in metadata_size.
                url_size = len(json.dumps(normalized, ensure_ascii=False).encode("utf-8")) - 2
                if metadata_size + url_size <= MERGED_PR_PAYLOAD_MAX_BYTES:
                    return normalized
            except (BetaStoreError, UnicodeError):
                pass
        skipped_invalid_urls += 1
        return None

    try:
        linked_sessions = {}
        for start in range(0, len(session_ids), SESSION_PAGE_MAX):
            linked_sessions.update(
                prs.read_many(session_ids[start : start + SESSION_PAGE_MAX], strict=True)
            )
    except UnreadablePullRequestsError as exc:
        raise BetaStoreError("Session PR sources cannot be read") from exc
    items = _session_items(linked_sessions, source_url)

    done = {
        stage.id
        for stage in project_stages(factory_settings(project.config)).end_stages
        if stage.outcome == DONE
    }
    cursor, read_events = None, 0
    for batch in range(SOURCE_MAX // PAGE_MAX + 1):
        page = runtime.tickets.list_tickets(project.id, after=cursor, limit=PAGE_MAX)
        if batch * PAGE_MAX + len(page.items) > SOURCE_MAX:
            raise BetaCapError("PR source tickets per refresh", SOURCE_MAX)
        for ticket in page.items:
            if ticket.stage_id not in done:
                continue
            events = _ticket_events(runtime, project.id, ticket.id, EVENT_MAX - read_events)
            read_events += len(events)
            moved_at = None
            urls = set()
            for event in events:
                changes = event.payload.get("changes")
                if (
                    event.kind == "updated"
                    and isinstance(changes, dict)
                    and changes.get("stage_id") == ticket.stage_id
                ):
                    moved_at = event.created_at
                if event.kind == "output" and event.payload.get("type") == "pull_request":
                    url = source_url(event.payload.get("url"))
                    if url is not None:
                        urls.add(url)
            if moved_at is None:
                continue
            for url in sorted(urls):
                item = items.setdefault(
                    url,
                    {
                        "v": 1,
                        "url": url,
                        "merged_at": None,
                        "session_id": None,
                        "ticket_ids": [],
                        "ticket_count": 0,
                    },
                )
                if item["merged_at"] is None or moved_at < item["merged_at"]:
                    item["merged_at"] = moved_at
                item["ticket_count"] += 1
                sample = item["ticket_ids"]
                sample.append((moved_at, ticket.id))
                sample.sort()
                del sample[TICKET_SAMPLE_MAX:]
        cursor = page.next_cursor
        if cursor is None:
            break
    else:
        raise BetaCapError("PR source tickets per refresh", SOURCE_MAX)
    if len(items) > min(2_000, DOC_KINDS["merged_prs"].cap):
        raise BetaCapError("merged_prs", min(2_000, DOC_KINDS["merged_prs"].cap))
    if diagnostics is not None:
        diagnostics["skipped_invalid_urls"] = skipped_invalid_urls
    return {
        pr_key(url): {**item, "ticket_ids": [ticket for _, ticket in item["ticket_ids"]]}
        for url, item in items.items()
    }


def _check_payload(payload: dict[str, Any]) -> None:
    """Check decoded and stored size before reconciliation removes any rows."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MERGED_PR_PAYLOAD_MAX_BYTES:
        raise BetaValueTooLargeError(
            f"A merged PR payload is at most {MERGED_PR_PAYLOAD_MAX_BYTES} JSON bytes"
        )
    if (
        len(seal(payload, domain=FACTORY_ENVELOPE_DOMAIN))
        > BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
    ):
        raise BetaValueTooLargeError("A merged PR payload exceeds its storage envelope limit")


def _writer_name(project_id: str) -> str:
    """Keep resumable state separate when the same project ID exists in two workspaces."""
    return f"pr-metrics:{current_workspace_id()}:{project_id}"


@contextmanager
def _writer(
    runtime: "FactoryRuntime", project_id: str
) -> Iterator[tuple[Callable[[], None], WorkerLease]]:
    """Serialize reports and rebuilds across servers, with time left before lease expiry."""
    name, holder = _writer_name(project_id), uuid.uuid4().hex
    store = runtime.beta
    if not runtime.beta_open(project_id):
        raise BetaStoreError("Factory is off for this project")
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        saved_state = store.acquire_lease(name, holder, 300)
        if saved_state is None:
            raise BetaRateLimitError(
                "A PR metrics write is already running", retry_after_seconds=5
            )
    deadline = time.monotonic() + 60

    def check() -> None:
        if time.monotonic() >= deadline:
            raise BetaRateLimitError("The PR metrics write ran out of time", retry_after_seconds=5)

    try:
        yield check, WorkerLease(name, holder)
    finally:
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            store.release_lease(name, holder, completed=not saved_state)


def refresh(runtime: "FactoryRuntime", project: "Project") -> dict[str, Any]:
    """Advance one bounded snapshot step for an Editor.

    Call again while building is true. After a 429, wait for Retry-After and retry;
    committed rows are safe to replay. Build rows allow a burst of 200 writes, then
    100 per second, and stop inserting at 40,000 shared documents. Ordinary beta
    kinds keep their own limits. There is no automatic retry loop.

    Tickets and events use the build's start time; session PR records reflect the
    build's duration. A provider-config change can hide mixed-case cached rows
    until an Editor refresh rebuilds their canonical identities.
    """
    from omnigent.factory.beta.pr_metrics_build import step

    return step(runtime, project)


class CommitLineStats(BaseModel):
    """Counts computed on the caller's checkout, with generated lines separated."""

    model_config = ConfigDict(extra="forbid", strict=True)
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    added: int = Field(ge=0, le=2**63 - 1)
    removed: int = Field(ge=0, le=2**63 - 1)
    raw_added: int = Field(ge=0, le=2**63 - 1)
    raw_removed: int = Field(ge=0, le=2**63 - 1)
    files: int = Field(ge=0, le=2**63 - 1)

    @model_validator(mode="after")
    def raw_counts_include_generated(self) -> "CommitLineStats":
        if self.added > self.raw_added or self.removed > self.raw_removed:
            raise ValueError("Raw line counts must include the non-generated lines")
        return self


class RecordLineStats(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    stats: list[CommitLineStats] = Field(min_length=1, max_length=LINE_STATS_BATCH_MAX)


def record(runtime: "FactoryRuntime", project_id: str, arguments: dict[str, Any]) -> int:
    """Validate the whole batch before writing, and keep the first report for each SHA."""
    try:
        batch = RecordLineStats.model_validate(arguments)
    except ValidationError as exc:
        raise BetaStoreError(
            "Supply 1 to 50 line-stat records with full lowercase SHAs "
            "and non-negative integer counts"
        ) from exc
    with _writer(runtime, project_id) as (check, lease):
        check()
        keys = list(dict.fromkeys(stats.sha for stats in batch.stats))
        existing = set(runtime.beta.get_docs(project_id, "line_stats", keys))
        recorded = 0
        for stats in batch.stats:
            check()
            if stats.sha in existing:
                continue
            payload = {"v": 1, **stats.model_dump(exclude={"sha"})}
            inserted = runtime.beta.put_doc(
                project_id, "line_stats", stats.sha, payload, insert_only=True, lease=lease
            )
            recorded += int(inserted)
            existing.add(stats.sha)
        return recorded


class StoredLineStats(CommitLineStats):
    v: Literal[1]


def _merged_pr(doc: Doc) -> dict[str, Any] | None:
    if re.fullmatch(r"(?:[0-9a-f]{32}:)?[0-9a-f]{32}", doc.key) is None:
        return None
    try:
        payload = doc.payload
        if "item" in payload:
            if type(payload.get("v")) is not int or payload["v"] != 1:
                return None
            payload = payload["item"]
        parsed = MergedPr.model_validate(payload)
        key = doc.key.rsplit(":", 1)[-1]
        if canonical_pr_url(parsed.url) != parsed.url or pr_key(parsed.url) != key:
            return None
        return parsed.model_dump()
    except (ValidationError, BetaStoreError, UnicodeError):
        return None


def _line_stats(doc: Doc) -> dict[str, Any] | None:
    if "sha" in doc.payload:
        return None
    try:
        return StoredLineStats.model_validate({"sha": doc.key, **doc.payload}).model_dump()
    except ValidationError:
        return None


def _refresh_status(doc: Doc | None) -> dict[str, Any] | None:
    if doc is None:
        return None
    try:
        payload = {
            key: value
            for key, value in doc.payload.items()
            if key not in {"building_generation", "cleanup"}
        }
        return RefreshStatus.model_validate(payload).model_dump(exclude_none=True)
    except ValidationError:
        return None


def record_tool(call: "BetaToolCall") -> str:
    """Record caller-computed commit statistics through the beta tool's Editor gate."""
    count = record(call.runtime, call.project.id, call.arguments)
    return f"Recorded line counts for {count} commits."


def _readable_sessions(request: Request, user_id: str | None, session_ids: set[str]) -> set[str]:
    """Resolve a page's session access from bounded caller and public grants."""
    permissions = request.app.state.permission_store
    if permissions is None or not session_ids:
        return session_ids
    if user_id is not None and effective_admin(permissions.is_admin(user_id)):
        return session_ids
    runtime = request.app.state.factory
    conversations = runtime.conversation_store
    if conversations is None:
        return set()
    sessions = conversations.get_conversations(list(session_ids), label_keys=())
    # Sub-agents inherit their root session's access, as the session routes do.
    roots = {session.root_conversation_id for session in sessions.values()}
    missing = roots - sessions.keys()
    if missing:
        sessions.update(conversations.get_conversations(list(missing), label_keys=()))
    grants = (
        permissions.list_for_sessions(list(roots), user_id=user_id) if user_id is not None else {}
    )
    public_grants = permissions.list_for_sessions(list(roots), user_id=RESERVED_USER_PUBLIC)
    readable: set[str] = set()
    remaining = []
    for root in roots:
        if root not in sessions:
            continue
        levels = {
            grant.user_id: grant.level
            for grant in grants.get(root, []) + public_grants.get(root, [])
        }
        access = ResolvedAccess(
            False,
            levels.get(user_id) if user_id is not None else None,
            levels.get(RESERVED_USER_PUBLIC),
        )
        if resolved_allows(access, LEVEL_READ):
            readable.add(root)
        else:
            remaining.append(sessions[root])
    readable.update(
        session_id
        for session_id, level in runtime.session_levels(user_id, remaining).items()
        if level >= LEVEL_READ
    )
    return {
        session_id
        for session_id in session_ids
        if session_id in sessions and sessions[session_id].root_conversation_id in readable
    }


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Mount JSON reads for viewers and rebuilds and reports for editors."""
    path = "/v1/projects/{project_id}/factory/beta"

    @router.get(path + "/merged-prs", responses={200: {"model": MergedPrPage}})
    async def merged_prs(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        after: str | None = None,
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """Read bounded pages of the currently served merged-PR generation.

        A page reads at most limit + 1 physical rows, including lookahead. Empty
        filtered pages may have next_cursor: keep paging. Opaque tokens expire after
        15 minutes and are bound to caller, project, endpoint, limit and generation.
        A stale, malformed or legacy cursor gets HTTP 400 / invalid_input: discard
        the pages and cursor and restart. Never combine pages from different generations.

        A build leaves the previous finished generation readable with refresh.building
        true. Without a valid finished marker, page 1 gets HTTP 409 / conflict and
        Viewers wait for an Editor refresh; an existing continuation gets 400.
        Each caller has four reusable slots per UTC day. A long list that cannot
        claim a slot gets 409 / conflict with no rows; a spent write rate gets 429 /
        rate_limited and Retry-After. A short list needs no slot and succeeds at a cap
        or the cursor write rate limit. Replays always re-check current access.
        """

        def read() -> dict[str, Any]:
            store = request.app.state.factory.beta
            marker = store.get_doc(caller.project.id, "merged_prs_refresh", "refresh")
            status = _refresh_status(marker)
            generation = status.get("generation") if status is not None else None
            if status is None or status.get("complete") is not True or generation is None:
                if after is not None:
                    raise BetaStoreError("Restart merged PR pagination from page 1")
                raise BetaRevisionConflictError(
                    "This hasn't been calculated yet; an Editor can refresh it"
                )
            position = None
            day, slot, nonce, retry = 0, 0, "", False
            now = int(time.time())
            if after is not None:
                day, slot, nonce = _parse_cursor(after)
                if generation is None or status is None or status["complete"] is not True:
                    raise BetaStoreError("Restart merged PR pagination from page 1")
                doc = store.get_doc(
                    caller.project.id, "merged_prs_cursor", _cursor_key(caller.user_id, slot, day)
                )
                position = _cursor_state(
                    doc.payload if doc else None, caller.project.id, generation, limit, now
                )
                if nonce not in (position.nonce, position.prev_nonce):
                    raise BetaStoreError("Restart merged PR pagination from page 1")
                retry = nonce == position.prev_nonce
            physical_after = (
                (position.prev_after if retry else position.after) if position else None
            )
            page = store.list_docs(
                caller.project.id,
                "merged_prs",
                prefix=generation + ":",
                after=physical_after,
                limit=limit,
                require_enabled=True,
            )
            items = [item for doc in page.items if (item := _merged_pr(doc)) is not None]
            unreadable = page.unreadable + len(page.items) - len(items)
            readable = _readable_sessions(
                request,
                caller.user_id,
                {item["session_id"] for item in items if item["session_id"]},
            )
            visible = []
            for item in items:
                if item["session_id"] is None or item["session_id"] in readable:
                    visible.append(item)
                elif item["ticket_count"]:
                    visible.append({**item, "session_id": None})
            if retry and position is not None and page.next_cursor != position.after:
                raise BetaStoreError("Restart merged PR pagination from page 1")
            next_cursor = None
            if page.next_cursor is not None:
                if not generation or status is None or not status["complete"]:
                    raise BetaStoreError("Refresh merged PRs before paging")
                if position is None:
                    next_cursor = _start_cursor(
                        store,
                        caller.project.id,
                        caller.user_id,
                        generation,
                        limit,
                        page.next_cursor,
                        now,
                    )
                elif retry:
                    next_cursor = f"m2.{day:05d}.{slot}.{position.nonce}"
                else:
                    next_cursor = _advance_cursor(
                        store,
                        caller.project.id,
                        caller.user_id,
                        day,
                        slot,
                        nonce,
                        generation,
                        limit,
                        page.next_cursor,
                        now,
                    )
            latest = store.get_doc(caller.project.id, "merged_prs_refresh", "refresh")
            latest_status = _refresh_status(latest)
            if (
                latest_status is None
                or latest_status.get("generation") != generation
                or latest_status["complete"] is not True
            ):
                raise BetaStoreError("Restart merged PR pagination from page 1")
            status = latest_status
            return {
                "items": visible,
                "next_cursor": next_cursor,
                "refresh": status,
                "unreadable": unreadable,
            }

        result = await asyncio.to_thread(read)
        try:
            await gate.project()(request, caller.project.id)
        except OmnigentError as exc:
            raise BetaStoreError("Restart merged PR pagination from page 1") from exc
        return result

    @router.post(path + "/merged-prs/refresh")
    async def rebuild(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))],
    ) -> dict[str, Any]:
        return await asyncio.to_thread(refresh, request.app.state.factory, caller.project)

    @router.get(path + "/line-stats")
    async def line_stats(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        after: str | None = None,
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        page = await asyncio.to_thread(
            request.app.state.factory.beta.list_docs,
            caller.project.id,
            "line_stats",
            after=after,
            limit=limit,
        )
        items = [item for doc in page.items if (item := _line_stats(doc)) is not None]
        return {
            "items": items,
            "next_cursor": page.next_cursor,
            "unreadable": page.unreadable + len(page.items) - len(items),
        }

    @router.post(path + "/line-stats")
    async def record_stats(
        request: Request,
        body: RecordLineStats,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))],
    ) -> dict[str, int]:
        count = await asyncio.to_thread(
            record, request.app.state.factory, caller.project.id, body.model_dump()
        )
        return {"recorded": count}
