"""Build merged-PR generations in small, fenced and replay-safe steps."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import uuid
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.db.db_models import (
    DEFAULT_WORKSPACE_ID,
    workspace_scope,
)
from omnigent.factory.beta import pr_metrics as metrics
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaRateLimitError,
    BetaRefreshBusyError,
    BetaRevisionConflictError,
    BetaStoreError,
    WorkerLease,
)
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.stages import DONE, project_stages
from omnigent.git_providers import EnvInstances, providers
from omnigent.server.session_pull_requests import open_store
from omnigent.stores.session_pull_request_store import (
    UnreadablePullRequestsError,
)

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime

# Leave room for gate checks, counter locks, fencing and other primary-key reads.
BATCH = 16
URL_MAX = 2_000
# Bump when canonical URL normalization changes, even with identical provider settings.
NORMALIZATION_VERSION = 3


_Phase = Literal[
    "reset_prs",
    "reset_staging",
    "sessions",
    "tickets",
    "apply",
    "ticket_cleanup",
    "count",
    "switch",
]


class TicketProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    created_at: int
    stage: str | None
    next: str | None = Field(pattern=r"^-?[0-9]{1,19}:[0-9a-f]{32}$")
    moved_at: int | None
    events: int = Field(ge=0)
    skips: int = Field(ge=0)


class CleanupGeneration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    generation: str = Field(pattern=r"^[0-9a-f]{32}$")
    rows: bool


class BuildState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1] = 1
    generation: str = Field(pattern=r"^[0-9a-f]{32}$")
    started_at: int = Field(ge=0)
    done_stages: list[str]
    normalization: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    count_after: str | None = None
    finished_count: int = Field(default=0, ge=0)
    served_at_start: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    phase: _Phase = "sessions"
    session_after: str | None = None
    active_session: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    pr_after: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    ticket_after: str | None = None
    ticket: dict[str, Any] | None = None
    event_after: str | None = None
    apply_after: str | None = None
    sessions_read: int = Field(default=0, ge=0)
    tickets_read: int = Field(default=0, ge=0)
    events_read: int = Field(default=0, ge=0)
    events_scanned: int = Field(default=0, ge=0)
    count: int = Field(default=0, ge=0, le=URL_MAX)
    skipped_invalid_urls: int = Field(default=0, ge=0)
    cleanup: list[dict[str, Any]] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def valid_positions(self) -> BuildState:
        if self.pr_after is not None and self.active_session is None:
            raise ValueError("A partial PR position must identify its session")
        if (
            self.session_after is not None
            and re.fullmatch(r"[0-9a-f]{32}", self.session_after) is None
        ):
            raise ValueError("Invalid saved session position")
        for cursor in (self.ticket_after, self.event_after):
            if cursor is not None and re.fullmatch(r"-?[0-9]{1,19}:[0-9a-f]{32}", cursor) is None:
                raise ValueError("Invalid saved source position")
        for cursor in (self.apply_after, self.count_after):
            if cursor is not None and re.fullmatch(r"(?:[0-9a-f]{2}){1,128}", cursor) is None:
                raise ValueError("Invalid saved document position")
        for item in self.cleanup:
            CleanupGeneration.model_validate(item)
        if self.ticket is not None:
            TicketProgress.model_validate(self.ticket)
        return self


def _normalization_fingerprint() -> str:
    """Identify the provider host assumptions used to derive saved URL identities."""
    instances = EnvInstances()
    configuration = [
        (descriptor.id, descriptor.default_hosts, sorted(instances.hosts_for(descriptor.id)))
        for descriptor in providers()
    ]
    return hashlib.sha256(
        json.dumps([NORMALIZATION_VERSION, configuration], separators=(",", ":")).encode()
    ).hexdigest()


def _public_head(head: dict[str, Any]) -> dict[str, Any] | None:
    status = metrics._refresh_status(
        metrics.Doc("", "merged_prs_refresh", "refresh", head, 0, None)
    )
    if status is not None and status["complete"] and not status.get("generation"):
        return None
    return status


def _queue(head: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    saved = head.get("cleanup", [])
    for item in saved if isinstance(saved, list) else []:
        if (
            isinstance(item, dict)
            and isinstance(item.get("generation"), str)
            and re.fullmatch(r"[0-9a-f]{32}", item["generation"])
            and type(item.get("rows")) is bool
        ):
            result.append({"generation": item["generation"], "rows": item["rows"]})
    return result[:3]


class _IntermediateBuildError(BetaStoreError):
    """A disposable generation must be rebuilt from authoritative sources."""


class Builder:
    def __init__(
        self,
        runtime: FactoryRuntime,
        project: Project,
        lease: WorkerLease,
        state: BuildState,
        head: dict[str, Any],
    ) -> None:
        self.runtime, self.project, self.store = runtime, project, runtime.beta
        self.lease, self.state, self.head = lease, state, head
        self.deadline = time.monotonic() + 10
        self.row_cache: dict[str, dict[str, Any]] = {}
        self.remaining = BATCH

    def check(self) -> None:
        if not self.runtime.beta_open(self.project.id):
            raise BetaStoreError("Factory is off for this project")
        if time.monotonic() >= self.deadline:
            raise BetaRateLimitError("The PR build step ran out of time", retry_after_seconds=1)

    def put(self, kind: str, key: str, payload: dict[str, Any], **kwargs: Any) -> bool:
        self.check()
        if kind == "merged_prs":
            metrics._check_payload(payload["item"])
        return self.store.put_doc(self.project.id, kind, key, payload, lease=self.lease, **kwargs)

    def write_head(self, payload: dict[str, Any]) -> None:
        current = self.store.get_doc(self.project.id, "merged_prs_refresh", "refresh")
        generation = current.payload.get("generation") if current else None
        valid = _public_head(current.payload) if current else None
        if generation != self.state.served_at_start and (
            self.state.served_at_start is not None or (valid is not None and valid["complete"])
        ):
            raise BetaRevisionConflictError("The merged PR generation changed; restart the build")
        self.put("merged_prs_refresh", "refresh", payload)
        self.head = payload

    def cleanup(self) -> bool:
        """Drain one small physical page, including damaged keys, before checking headroom."""
        if not self.state.cleanup:
            return False
        item = self.state.cleanup[0]
        generation, rows = item["generation"], item["rows"]
        # Never delete served PR rows. Staging for that generation may be removed.
        kind = "merged_prs" if rows else "merged_prs_staging"
        served = _public_head(self.head)
        if (
            rows
            and served is not None
            and served["complete"]
            and generation == self.head.get("generation")
        ):
            raise BetaStoreError("Cannot clean up the served generation")
        page = self.store.list_docs(
            self.project.id, kind, prefix=generation + ":", limit=BATCH, require_enabled=True
        )
        for raw in page.raw_keys:
            self.check()
            self.store.delete_doc_by_raw_key(self.project.id, kind, raw, lease=self.lease)
        if page.next_cursor is None:
            if rows:
                item["rows"] = False
            else:
                self.state.cleanup.pop(0)
            self.write_head({**self.head, "cleanup": copy.deepcopy(self.state.cleanup)})
        return True

    def reset(self, kind: str, next_phase: _Phase) -> None:
        """Without a finished head, all cached rows are unserved and may be reset."""
        served = _public_head(self.head)
        if served is not None and served["complete"]:
            raise BetaStoreError("Cannot reset a served generation")
        page = self.store.list_docs(self.project.id, kind, limit=BATCH, require_enabled=True)
        for key in page.raw_keys:
            self.check()
            self.store.delete_doc_by_raw_key(self.project.id, kind, key, lease=self.lease)
        if page.next_cursor is None:
            self.state.phase = next_phase

    def reset_prs(self) -> None:
        self.reset("merged_prs", "reset_staging")

    def reset_staging(self) -> None:
        self.reset("merged_prs_staging", "sessions")

    def url(self, value: object) -> str | None:
        if not isinstance(value, str):
            self.state.skipped_invalid_urls += 1
            return None
        try:
            url = metrics.canonical_pr_url(value)
            # Reserve the full bounded ticket sample before accepting a source URL.
            reserved = {
                "v": 1,
                "url": url,
                "merged_at": -(2**63),
                "session_id": "0" * 32,
                "ticket_ids": ["0" * 32] * metrics.TICKET_SAMPLE_MAX,
                "ticket_count": metrics.SOURCE_MAX,
            }
            if (
                len(json.dumps(reserved, separators=(",", ":"), ensure_ascii=False).encode())
                > metrics.MERGED_PR_PAYLOAD_MAX_BYTES
            ):
                raise BetaStoreError("A source URL exceeds the PR payload budget")
            return url
        except (BetaStoreError, UnicodeError):
            self.state.skipped_invalid_urls += 1
            return None

    def row(self, url: str, position: str) -> tuple[str, dict[str, Any]]:
        key = f"{self.state.generation}:{metrics.pr_key(url)}"
        if key in self.row_cache:
            row = self.row_cache[key]
        else:
            page = self.store.list_docs(
                self.project.id, "merged_prs", prefix=key, limit=1, require_enabled=True
            )
            if page.unreadable:
                raise _IntermediateBuildError("The building PR row cannot be read safely")
            saved = page.items[0] if page.items else None
            if saved is not None and (
                metrics._merged_pr(saved) is None
                or not isinstance(saved.payload.get("applied_through"), dict)
            ):
                raise _IntermediateBuildError("The building PR row cannot be read safely")
            row = copy.deepcopy(saved.payload) if saved else {}
        if not row:
            row = {
                "v": 1,
                "item": {
                    "v": 1,
                    "url": url,
                    "merged_at": None,
                    "session_id": None,
                    "ticket_ids": [],
                    "ticket_count": 0,
                },
                "claim": None,
                "sample": [],
                "applied_through": {},
                "created_by": position,
            }
        # Recompute checkpoint totals even if this row committed before a stopped step.
        if row.get("created_by") == position:
            if self.state.count >= URL_MAX:
                raise BetaCapError("merged_prs", URL_MAX)
            self.state.count += 1
        self.row_cache[key] = row
        return key, row

    def sessions(self) -> None:
        """Keep the strongest global claim before any reader-specific filtering."""
        prs = open_store(self.runtime.conversation_store)
        if prs is None:
            raise BetaStoreError("Session PR storage is unavailable")
        conversations = self.runtime.conversation_store
        if conversations is None:
            raise BetaStoreError("Session storage is unavailable")
        page_size = min(BATCH, metrics.SESSION_PAGE_MAX)
        ids = conversations.list_project_conversation_ids_page(
            self.project.id,
            after=self.state.active_session or self.state.session_after,
            include_after=self.state.active_session is not None,
            limit=page_size,
        )
        try:
            sources = prs.read_many(ids, strict=True)
        except UnreadablePullRequestsError as exc:
            raise BetaStoreError("Session PR sources cannot be read") from exc
        pending: dict[str, dict[str, Any]] = {}

        def flush() -> None:
            for key, row in pending.items():
                self.put("merged_prs", key, row)

        consumed = 0
        for session_id in ids:
            if consumed >= BATCH:
                flush()
                return
            if self.state.active_session != session_id:
                self.state.active_session, self.state.pr_after = session_id, None
                self.state.sessions_read += 1
                if self.state.sessions_read > metrics.SOURCE_MAX:
                    raise BetaCapError("PR source sessions per refresh", metrics.SOURCE_MAX)
            source = sources.get(session_id)
            # Display order changes when reports update recency or unlink PRs.
            # Resume and replay by the stored membership's stable URL identity.
            entries = (
                sorted(
                    (
                        (
                            hashlib.sha256(pr.url.encode(errors="surrogatepass")).hexdigest()[:32],
                            pr,
                        )
                        for pr in source.entries
                    ),
                    key=lambda item: item[0],
                )
                if source is not None
                else []
            )
            for identity, pr in entries:
                if self.state.pr_after is not None and identity <= self.state.pr_after:
                    continue
                if consumed >= BATCH:
                    flush()
                    return
                self.state.pr_after = identity
                consumed += 1
                if pr.state != "MERGED":
                    continue
                url = self.url(pr.url)
                if url is None:
                    continue
                position = f"{session_id}:{identity}"
                key, row = self.row(url, "s:" + position)
                if row["applied_through"].get("sessions", "") >= position:
                    continue
                claim = list(metrics._session_claim(session_id, pr))
                if row["claim"] is None or claim < row["claim"]:
                    row["claim"] = claim
                    row["item"]["session_id"] = session_id
                row["applied_through"]["sessions"] = position
                pending[key] = row
            self.state.session_after = session_id
            self.state.active_session, self.state.pr_after = None, None
        flush()
        if len(ids) < page_size:
            self.state.phase = "tickets"

    def tickets(self) -> None:
        if self.state.ticket is None:
            page = self.runtime.tickets.list_tickets(
                self.project.id, after=self.state.ticket_after, limit=1
            )
            self.remaining -= 1
            if not page.items:
                self.state.phase = "count"
                return
            ticket = page.items[0]
            self.state.tickets_read += 1
            if self.state.tickets_read > metrics.SOURCE_MAX:
                raise BetaCapError("PR source tickets per refresh", metrics.SOURCE_MAX)
            self.state.ticket = {
                "id": ticket.id,
                "created_at": ticket.created_at,
                "stage": None,
                "next": page.next_cursor,
                "moved_at": None,
                "events": 0,
                "skips": 0,
            }
            if ticket.created_at > self.state.started_at:
                self.next_ticket()
                return
            if self.remaining == 0:
                return
        ticket = self.state.ticket
        page = self.runtime.tickets.list_events(
            self.project.id, ticket["id"], after=self.state.event_after, limit=self.remaining
        )
        if not page.items:
            self.remaining -= 1
        for event in page.items:
            # Reserve time for the fenced checkpoint instead of replaying a slow page.
            if time.monotonic() >= self.deadline - 2:
                return
            self.remaining -= 1
            self.state.event_after = f"{event.position}:{event.id}"
            self.state.events_scanned += 1
            if event.created_at > self.state.started_at:
                continue
            ticket["events"] += 1
            if event.kind == "created":
                stage = event.payload.get("stage")
                if isinstance(stage, dict):
                    ticket["stage"] = stage.get("id")
            changes = event.payload.get("changes")
            if (
                event.kind == "updated"
                and isinstance(changes, dict)
                and isinstance(changes.get("stage_id"), str)
            ):
                ticket["stage"] = changes["stage_id"]
                # Events ascend: the last match is the latest move into the current done stage.
                ticket["moved_at"] = event.created_at
            if event.kind == "output" and event.payload.get("type") == "pull_request":
                before = self.state.skipped_invalid_urls
                url = self.url(event.payload.get("url"))
                ticket["skips"] += self.state.skipped_invalid_urls - before
                self.state.skipped_invalid_urls = before
                if url is not None:
                    key = f"{self.state.generation}:{ticket['id']}:{metrics.pr_key(url)}"
                    self.put(
                        "merged_prs_staging",
                        key,
                        {
                            "v": 1,
                            "url": url,
                            "applied_through": {"tickets": [event.position, event.id]},
                        },
                        insert_only=True,
                    )
        self.state.event_after = page.next_cursor
        if page.next_cursor is None:
            eligible = ticket["stage"] in self.state.done_stages and ticket["moved_at"] is not None
            if eligible:
                self.state.events_read += ticket["events"]
                self.state.skipped_invalid_urls += ticket["skips"]
                if self.state.events_read > metrics.EVENT_MAX:
                    raise BetaCapError("PR source events per refresh", metrics.EVENT_MAX)
            self.state.phase = "apply" if eligible else "ticket_cleanup"

    def apply(self) -> None:
        ticket = self.state.ticket
        assert ticket is not None
        prefix = f"{self.state.generation}:{ticket['id']}:"
        page = self.store.list_docs(
            self.project.id,
            "merged_prs_staging",
            prefix=prefix,
            after=self.state.apply_after,
            limit=self.remaining,
            require_enabled=True,
        )
        self.remaining -= max(1, len(page.raw_keys))
        if page.unreadable:
            raise _IntermediateBuildError("The staged PR sources cannot be read")
        position = [ticket["created_at"], ticket["id"]]
        for doc in page.items:
            url = doc.payload.get("url")
            try:
                if (
                    type(doc.payload.get("v")) is not int
                    or doc.payload["v"] != 1
                    or not isinstance(url, str)
                    or metrics.canonical_pr_url(url) != url
                ):
                    raise BetaStoreError("Unsupported staged PR payload")
            except (BetaStoreError, UnicodeError) as exc:
                raise _IntermediateBuildError("The staged PR URL cannot be read") from exc
            key, row = self.row(url, "t:" + ticket["id"])
            previous = row["applied_through"].get("tickets")
            # Tickets descend by (created_at, id); equal or newer positions are replays.
            if previous is not None and position >= previous:
                continue
            item, moved_at = row["item"], ticket["moved_at"]
            item["merged_at"] = (
                min(item["merged_at"], moved_at) if item["merged_at"] is not None else moved_at
            )
            item["ticket_count"] += 1
            sample = sorted([*row["sample"], [moved_at, ticket["id"]]])[
                : metrics.TICKET_SAMPLE_MAX
            ]
            row["sample"], item["ticket_ids"] = sample, [entry[1] for entry in sample]
            row["applied_through"]["tickets"] = position
            self.put("merged_prs", key, row)
        self.state.apply_after = page.next_cursor
        if page.next_cursor is None:
            # Persist counts before deleting staging: a stopped step can replay its inputs.
            self.state.phase = "ticket_cleanup"

    def ticket_cleanup(self) -> None:
        ticket = self.state.ticket
        assert ticket is not None
        page = self.store.list_docs(
            self.project.id,
            "merged_prs_staging",
            prefix=f"{self.state.generation}:{ticket['id']}:",
            limit=self.remaining,
            require_enabled=True,
        )
        self.remaining -= max(1, len(page.raw_keys))
        for key in page.raw_keys:
            self.check()
            self.store.delete_doc_by_raw_key(
                self.project.id, "merged_prs_staging", key, lease=self.lease
            )
        if page.next_cursor is None:
            self.next_ticket()

    def next_ticket(self) -> None:
        assert self.state.ticket is not None
        self.state.ticket_after = self.state.ticket["next"]
        self.state.ticket, self.state.event_after, self.state.apply_after = None, None, None
        self.state.phase = "tickets" if self.state.ticket_after is not None else "count"

    def count(self) -> None:
        page = self.store.list_docs(
            self.project.id,
            "merged_prs",
            prefix=self.state.generation + ":",
            after=self.state.count_after,
            limit=BATCH,
            require_enabled=True,
        )
        if page.unreadable or any(metrics._merged_pr(doc) is None for doc in page.items):
            raise _IntermediateBuildError("The completed PR generation cannot be read")
        self.state.finished_count += len(page.raw_keys)
        if self.state.finished_count > URL_MAX:
            raise BetaCapError("merged_prs", URL_MAX)
        self.state.count_after = page.next_cursor
        if page.next_cursor is None:
            self.state.count = self.state.finished_count
            self.state.phase = "switch"

    def response(
        self, *, complete: bool = False, phase_override: str | None = None
    ) -> dict[str, Any]:
        head = _public_head(self.head)
        return {
            "complete": complete,
            "building": not complete,
            "building_generation": None if complete else self.state.generation,
            "generation": head.get("generation") if head and head["complete"] else None,
            "refreshed_at": head.get("refreshed_at") if head and head["complete"] else None,
            "count": head.get("count") if head and head["complete"] else None,
            "skips": {"skipped_invalid_urls": head.get("skipped_invalid_urls", 0)}
            if head and head["complete"]
            else None,
            "progress": None
            if complete
            else {
                "phase": phase_override
                or (
                    "cleanup"
                    if self.state.phase in {"ticket_cleanup", "reset_prs", "reset_staging"}
                    else self.state.phase
                ),
                "sources_read": self.state.sessions_read
                + self.state.tickets_read
                + self.state.events_scanned,
            },
        }

    def switch(self) -> dict[str, Any]:
        cleanup = copy.deepcopy(self.state.cleanup)
        if self.state.served_at_start:
            cleanup.append({"generation": self.state.served_at_start, "rows": True})
        # All completed tickets have already removed their staging rows.
        head = {
            "v": 1,
            "complete": True,
            "building": False,
            "generation": self.state.generation,
            "refreshed_at": int(metrics.time.time()),
            "started_at": self.state.started_at,
            "count": self.state.count,
            "skipped_invalid_urls": self.state.skipped_invalid_urls,
            "cleanup": cleanup,
        }
        self.write_head(head)
        return self.response(complete=True)


def step(runtime: FactoryRuntime, project: Project) -> dict[str, Any]:
    """Advance bounded work; checkpoint between ticket phases before removing inputs."""
    if not runtime.beta_open(project.id):
        raise BetaStoreError("Factory is off for this project")
    store, name, holder = runtime.beta, metrics._writer_name(project.id), uuid.uuid4().hex
    normalization = _normalization_fingerprint()
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        saved = store.acquire_lease(name, holder, 60)
    if saved is None:
        raise BetaRefreshBusyError("A refresh is already running")
    lease, completed = WorkerLease(name, holder), False
    builder: Builder | None = None
    try:
        doc = store.get_doc(project.id, "merged_prs_refresh", "refresh")
        head = copy.deepcopy(doc.payload) if doc is not None else {}
        served = _public_head(head)
        has_served = served is not None and served["complete"] is True
        try:
            state = BuildState.model_validate(saved)
            if state.normalization != normalization:
                raise ValueError("The PR normalization configuration changed")
            if has_served and head.get("generation") not in (
                state.served_at_start,
                state.generation,
            ):
                raise ValueError("The saved build was superseded")
            if not has_served and state.served_at_start is not None:
                raise ValueError("The served generation was lost")
            if (
                has_served
                and state.phase in {"reset_prs", "reset_staging"}
                and head.get("generation") != state.generation
            ):
                raise ValueError("A served generation cannot be reset")
            if not has_served and not (
                served is not None and head.get("building_generation") == state.generation
            ):
                raise ValueError("The build head was lost")
        except ValueError:
            cleanup = _queue(head) if has_served else []
            abandoned = head.get("building_generation")
            if (
                has_served
                and isinstance(abandoned, str)
                and re.fullmatch(r"[0-9a-f]{32}", abandoned)
            ):
                cleanup.append({"generation": abandoned, "rows": True})
            state = BuildState(
                generation=uuid.uuid4().hex,
                phase="sessions" if has_served else "reset_prs",
                started_at=int(metrics.time.time()),
                normalization=normalization,
                done_stages=[
                    stage.id
                    for stage in project_stages(factory_settings(project.config)).end_stages
                    if stage.outcome == DONE
                ],
                served_at_start=head.get("generation") if has_served else None,
                cleanup=cleanup[:3],
            )
            if not runtime.beta_open(project.id):
                raise BetaStoreError("Factory is off for this project") from None
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                store.checkpoint_lease(name, holder, 60, state=state.model_dump())
        builder = Builder(runtime, project, lease, state, head)
        if head.get("complete") is True and head.get("generation") == state.generation:
            # A stop between the fenced switch and lease release has already finished.
            completed = True
            return builder.response(complete=True)
        abandoned = builder.head.get("building_generation")
        if (
            has_served
            and isinstance(abandoned, str)
            and abandoned != state.generation
            and re.fullmatch(r"[0-9a-f]{32}", abandoned)
            and (
                len(state.cleanup) < 3
                or any(item["generation"] == abandoned for item in state.cleanup)
            )
        ):
            if not any(item["generation"] == abandoned for item in state.cleanup):
                state.cleanup.append({"generation": abandoned, "rows": True})
            builder.write_head(
                {
                    **builder.head,
                    "building": False,
                    "building_generation": None,
                    "cleanup": copy.deepcopy(state.cleanup),
                }
            )
        cleanup_only = len(state.cleanup) >= 3
        if builder.cleanup():
            cleanup_only = True
        if cleanup_only:
            result = builder.response(phase_override="cleanup")
        else:
            if builder.head.get("building_generation") != state.generation:
                base = builder.head if has_served else {"v": 1, "complete": False}
                builder.write_head(
                    {
                        **base,
                        "v": 1,
                        "building": True,
                        "building_generation": state.generation,
                        "cleanup": copy.deepcopy(state.cleanup),
                    }
                )
            if state.phase == "switch":
                result, completed = builder.switch(), True
                return result
            ticket_phases = {"tickets", "apply", "ticket_cleanup"}
            phase = state.phase
            getattr(builder, phase)()
            while (
                phase in ticket_phases
                and state.phase in ticket_phases
                and builder.remaining > 0
                and time.monotonic() < builder.deadline - 2
            ):
                # Persist applied counts before cleanup removes their replay inputs.
                builder.check()
                with workspace_scope(DEFAULT_WORKSPACE_ID):
                    store.checkpoint_lease(name, holder, 60, state=state.model_dump())
                phase = state.phase
                getattr(builder, phase)()
            result = builder.response()
        builder.check()
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            store.checkpoint_lease(name, holder, 60, state=state.model_dump())
        return result
    except (BetaCapError, _IntermediateBuildError):
        # Discard incomplete work while preserving served rows and bounded cleanup.
        if builder is not None:
            queue = copy.deepcopy(builder.state.cleanup)
            if builder.head.get("building_generation") == builder.state.generation:
                queue.append({"generation": builder.state.generation, "rows": True})
                builder.write_head(
                    {
                        **builder.head,
                        "building": False,
                        "building_generation": None,
                        "cleanup": queue[:3],
                    }
                )
            completed = True
        raise
    finally:
        if runtime.beta_open(project.id):
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                store.release_lease(name, holder, completed=completed)
