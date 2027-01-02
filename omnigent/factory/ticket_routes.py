"""Factory's board routes: a project's tickets, their activity, linked sessions and search,
and what each person has read.

The rules live in :mod:`omnigent.factory.tickets`. Each route passes the Factory gate
at the least level its action needs, and the service checks the rest, such as who
may give a sign-off or post a final update. Assignees are shown by their role's
current name.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import logging
import time
from collections.abc import Callable
from typing import Annotated, Any, ClassVar, Literal, Self, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    StrictBool,
    ValidationError,
    model_validator,
)
from pydantic_core import InitErrorDetails

from omnigent.factory import gitlab_status, inbox, sign_off_actions, tickets
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for, require_project
from omnigent.factory.module import gate
from omnigent.factory.runtime import TicketActivityChange, collect_ticket_writes
from omnigent.factory.ticket_card_status import enrich_ticket_page, name_linked_sessions
from omnigent.factory.ticket_outputs import OUTPUT_URL_MAX_CHARS, OUTPUTS_MAX
from omnigent.factory.ticket_store import (
    DELETE_BATCH,
    EVENT_PAGE_MAX,
    FILTER_COUNT_LANES_MAX,
    OWNER_ID_MAX_CHARS,
    RELATED_IDS_MAX,
    TICKET_PAGE_MAX,
    priority_levels,
)
from omnigent.factory.work_rules import approval_id_input
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server import github_pr_status
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.server.scheduled import session_triggers

#: Default page of the ticket and activity listings.
TICKET_PAGE = 50
#: Limit each cleanup request to 5,000 rows while transactions stay small.
DELETE_BATCHES_PER_REQUEST = 25
#: Yield between transactions after about two seconds so requests stay short.
DELETE_REQUEST_SECONDS = 2.0
#: Latest ``completed_since`` the ticket list takes, in Unix seconds (year 9999).
COMPLETED_SINCE_MAX = 253_402_300_799
_ID_MAX_CHARS = 64
_CURSOR_MAX_CHARS = 200
#: A lanes cursor carries one base64url owner id: 256 characters of up to 4 UTF-8 bytes
#: each encode to at most 1,366 characters, plus the cursor's group prefix.
_LANE_CURSOR_MAX_CHARS = 1_400
_QUERY_MAX_CHARS = 500
OWNER_FILTER_MAX = 100
#: One value per priority level, 0 through 4.
PRIORITY_FILTER_MAX = 5
_AUDIENCE = (
    "Who it's for. Left out, a person's comment is for the human and an agent's for "
    "agents; a final update is always for the human."
)
_FINAL = (
    "Post the comment as the ticket's final update, for the human. Only for a ticket "
    "in an end stage, or that this edit moves to one; needs Editor."
)

ExpectedPosition = Annotated[
    int | None,
    Field(
        default=None,
        strict=True,
        ge=0,
        le=2**31 - 1,
        description="Only write if last_position still matches; otherwise return 409.",
    ),
]

Audience = Literal["human", "agents"]
Key = Annotated[str, Field(min_length=1, max_length=tickets.LABEL_KEY_MAX_CHARS)]
Id = Annotated[str, Field(min_length=1, max_length=_ID_MAX_CHARS)]


class Label(BaseModel):
    """A ticket label; an ``assignee`` takes a role's name or id, or a person's email."""

    model_config = ConfigDict(extra="forbid")

    key: Key
    value: str = Field(default="", max_length=tickets.LABEL_VALUE_MAX_CHARS)


class Output(BaseModel):
    """A pull request the ticket's work opened, listed on the ticket with its live state."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["pull_request"]
    url: str = Field(min_length=1, max_length=OUTPUT_URL_MAX_CHARS)


_OUTPUTS = "Pull requests to list on the ticket; add each one the work opens once."


class TicketCreate(BaseModel):
    """A new ticket; it starts in the project's first stage unless another is named."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=tickets.TITLE_MAX_CHARS)
    description: str = Field(default="", max_length=tickets.DESCRIPTION_MAX_CHARS)
    stage_id: Id | None = None
    priority: int = Field(
        default=0, ge=0, le=4, description="0 none, 1 Urgent, 2 High, 3 Medium, 4 Low."
    )
    labels: list[Label] = Field(default_factory=list, max_length=tickets.LABELS_MAX)
    related_ids: list[Id] = Field(default_factory=list, max_length=RELATED_IDS_MAX)
    source_ticket_id: Id | None = Field(
        default=None,
        description=(
            "Optional same-project source ticket for a follow-up (Editor required). "
            "It is linked as related; follow_up_for selects requester and owner. "
            "No source labels or approvals are copied; the actual filer stays in the audit."
        ),
    )
    follow_up_for: Literal["source_owner", "caller"] | None = Field(
        default=None,
        description=(
            "With source_ticket_id: source_owner attributes an autonomous follow-up to the "
            "source owner; caller attributes a deliberately requested follow-up to the current "
            "person. Defaults to source_owner for agent calls and caller for direct human calls. "
            "Direct human calls must use caller. An agent acting on an explicit human "
            "request must select caller (the person this session acts for). "
            "Approval rules use the chosen requester; audit and permissions keep the caller."
        ),
    )
    external_ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=OUTPUT_URL_MAX_CHARS,
        description="Optional HTTP or HTTPS URL saved as a link on the new ticket.",
    )


class TicketEdit(BaseModel):
    """Changes to a ticket, made at once; a field left out is kept.

    To guard a write, read the ticket's ``last_position`` and pass it, for example
    ``{"title": "Ready", "expected_last_position": 3}``. A mismatch returns 409.
    This compares ticket activity, not all state: linked session state and project
    settings may change without advancing the ticket's position.
    """

    model_config = ConfigDict(extra="forbid")

    expected_last_position: ExpectedPosition = None
    title: str | None = Field(default=None, min_length=1, max_length=tickets.TITLE_MAX_CHARS)
    description: str | None = Field(default=None, max_length=tickets.DESCRIPTION_MAX_CHARS)
    stage_id: Id | None = None
    priority: int | None = Field(
        default=None,
        ge=0,
        le=4,
        description="0 none, 1 Urgent, 2 High, 3 Medium, 4 Low; 0 clears it.",
    )
    add_labels: list[Label] = Field(
        default_factory=list,
        max_length=tickets.LABELS_MAX,
        description="Labels to add, replacing same-key ones, applied to the labels as they are.",
        examples=[[{"key": "needs-human", "value": "Choose the wording"}]],
    )
    remove_labels: list[Key] = Field(default_factory=list, max_length=tickets.LABELS_MAX)
    related_ids: list[Id] | None = Field(default=None, max_length=RELATED_IDS_MAX)
    comment: str | None = Field(
        default=None,
        min_length=1,
        max_length=tickets.COMMENT_MAX_CHARS,
        description="For a needs-human ask, the exact question with an @mention of who decides.",
        examples=[
            "@owner@example.com Which wording should we use? Waiting: release notes. "
            "Meanwhile: review the tests."
        ],
    )
    ask_options: list[str] | None = Field(
        default=None,
        description=(
            "Optional choices for a new question ask: 2–6 unique, one-line, trimmed "
            "strings of 1–120 code points, without @ or control or invisible characters."
        ),
    )
    audience: Audience | None = Field(default=None, description=_AUDIENCE)
    final: StrictBool = Field(default=False, description=_FINAL)
    outputs: list[Output] = Field(
        default_factory=list, max_length=OUTPUTS_MAX, description=_OUTPUTS
    )


class TicketOwnerChange(BaseModel):
    """A compare-and-set handoff, separate from ordinary Editor fields."""

    model_config = ConfigDict(extra="forbid")
    owner_id: str = Field(min_length=1, max_length=OWNER_ID_MAX_CHARS)
    expected_owner_id: str | None = Field(max_length=OWNER_ID_MAX_CHARS)


class TicketSignOff(BaseModel):
    """A human signs off on one requirement from the view they read."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^(approved|owner-ok|product-ok|risk-ok|[0-9a-f]{32})$")
    sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    withdraw: StrictBool = False
    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def _identity_alias(cls, value: Any) -> Any:
        # Deprecated key request alias; remove in 0.30.0.
        return approval_id_input(value)

    @model_validator(mode="after")
    def validate_scope(self) -> "TicketSignOff":
        if (self.sha is not None) != (self.id in ("approved", "owner-ok") and not self.withdraw):
            raise ValueError("Supply a full commit SHA only for commit approvals")
        return self


class CommentCreate(BaseModel):
    """A comment on a ticket; expected_last_position has the same limits as TicketEdit."""

    model_config = ConfigDict(extra="forbid")

    expected_last_position: ExpectedPosition = None
    text: str = Field(min_length=1, max_length=tickets.COMMENT_MAX_CHARS)
    audience: Audience | None = Field(default=None, description=_AUDIENCE)
    final: StrictBool = Field(default=False, description=_FINAL)
    outputs: list[Output] = Field(
        default_factory=list, max_length=OUTPUTS_MAX, description=_OUTPUTS
    )


class SeenMark(BaseModel):
    """The latest activity position the person has read on a ticket."""

    model_config = ConfigDict(extra="forbid")

    position: int = Field(ge=0, le=2**31 - 1)


class SessionLink(BaseModel):
    """What a linked session did on the ticket."""

    model_config = ConfigDict(extra="forbid")

    involvement: str | None = Field(default=None, max_length=tickets.INVOLVEMENT_MAX_CHARS)


TicketId = Annotated[str, Path(max_length=_ID_MAX_CHARS)]
TicketNumberReference = Annotated[str, Path(max_length=_ID_MAX_CHARS)]
SessionId = Annotated[str, Path(max_length=_ID_MAX_CHARS)]
Cursor = Annotated[str | None, Query(max_length=_CURSOR_MAX_CHARS)]
StageFilter = Annotated[str | None, Query(max_length=_ID_MAX_CHARS)]
NeedsFilter = Literal["you", "input"]
_EMPTY_HINT = "; present but empty for tickets without one."
OwnerFilter = Annotated[
    list[Annotated[str, Field(max_length=OWNER_ID_MAX_CHARS)]] | None,
    Query(
        description="Exact user ids responsible for tickets; repeated values match any owner"
        + _EMPTY_HINT,
    ),
]


def _bound_priorities(levels: list[Any] | None) -> list[Any] | None:
    if levels is not None and len(levels) > PRIORITY_FILTER_MAX:
        raise HTTPException(400, f"Select at most {PRIORITY_FILTER_MAX} priority values")
    return levels


PriorityFilter = Annotated[
    list[int] | None,
    Query(description="Priority levels 0 through 4; repeat to match any selected level"),
    BeforeValidator(_bound_priorities),
]


def _priority_echo(levels: list[int] | None) -> dict[str, Any]:
    return (
        {"applied_priorities": sorted(priority_levels(levels) or ())} if levels is not None else {}
    )


def _owners(values: list[str] | None) -> str | tuple[str, ...] | None:
    selected = sorted(set(values or []))
    if len(selected) > OWNER_FILTER_MAX:
        raise HTTPException(400, f"Select at most {OWNER_FILTER_MAX} distinct owners")
    return selected[0] if len(selected) == 1 else tuple(selected) if selected else None


Group = Literal["owner", "kind"]
LaneValues = Annotated[
    list[Annotated[str, Field(max_length=OWNER_ID_MAX_CHARS)]] | None,
    Query(alias="value", min_length=1, max_length=FILTER_COUNT_LANES_MAX),
]


class PriorityModeQuery(BaseModel):
    """Validate new filters only when their board mode uses them."""

    legacy_ignored: ClassVar[tuple[str, ...]] = ()

    @model_validator(mode="before")
    @classmethod
    def ignore_inactive_filters(cls, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("priority") is None and (
            "order" not in cls.model_fields or data.get("order", "newest") == "newest"
        ):
            return {name: value for name, value in data.items() if name not in cls.legacy_ignored}
        return data


class ReadStateQuery(PriorityModeQuery):
    """Preserve legacy marker pages unless a filtered board mode is selected."""

    legacy_ignored = ("needs", "owner", "kind", "q")

    stage_id: StageFilter = None
    priority: PriorityFilter = None
    order: Literal["newest", "priority"] = "newest"
    needs: NeedsFilter | None = None
    owner: OwnerFilter = None
    kind: str | None = Field(default=None, max_length=64)
    q: str | None = None
    after: Cursor = None
    limit: int = Field(default=TICKET_PAGE, ge=1, le=TICKET_PAGE_MAX)


class TicketCountsQuery(PriorityModeQuery):
    """Keep lane validation ordered while allowing priority totals without lanes."""

    legacy_ignored = ("kind",)

    group: Group | None = None
    values: LaneValues = None
    needs: NeedsFilter | None = None
    owner: OwnerFilter = None
    q: str | None = Field(default=None, max_length=_QUERY_MAX_CHARS)
    priority: PriorityFilter = None
    kind: str | None = None

    @model_validator(mode="wrap")
    @classmethod
    def validate_lanes(
        cls, data: dict[str, Any], handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        if data.get("priority") is not None:
            return handler(data)
        errors: list[InitErrorDetails] = [
            {"type": "missing", "loc": (name,), "input": None}
            for name in ("group", "value")
            if name not in data
        ]
        try:
            query = handler(data)
        except ValidationError as exc:
            if not errors:
                raise
            errors.extend(cast(list[InitErrorDetails], exc.errors(include_url=False)))
        else:
            if not errors:
                return query
        order = {
            field.alias or name: index
            for index, (name, field) in enumerate(cls.model_fields.items())
        }
        errors.sort(key=lambda error: order[error["loc"][0]])
        raise ValidationError.from_exception_data(cls.__name__, errors)


_logger = logging.getLogger(__name__)


def _owner_echo(values: list[str] | None) -> dict[str, Any]:
    selected = sorted(set(values or []))
    return {"applied_owners": selected} if len(selected) > 1 else {}


def _listing(
    page: dict[str, Any], owner: list[str] | None = None, priority: list[int] | None = None
) -> dict[str, Any]:
    return {
        "object": "list",
        "data": page["data"],
        "next_cursor": page["next_cursor"],
        **_owner_echo(owner),
        **_priority_echo(priority),
    }


async def _record_triggers(changes: list[TicketActivityChange]) -> None:
    """Record a request's ticket writes as automation occurrences, joined with the request."""
    try:
        await to_thread_joined(session_triggers.record_ticket_changes, changes)
    except Exception:
        _logger.exception("Could not record automation occurrences for ticket writes")


async def run_write(
    background: BackgroundTasks,
    request: Request,
    caller: FactoryCaller,
    action: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Run a ticket write, then push its events and, without a ticket listener, record its
    triggers.

    Both run after the response, in this request's background tasks. The write itself runs
    joined, so a cancelled request waits for its commit, and the changes the commit made are
    collected and handled before the cancellation reaches the request.
    """
    factory = factory_for(request, caller.project.user_id)
    push = request.app.state.factory_push
    with collect_ticket_writes() as changes:
        try:
            result = await to_thread_joined(action, factory, caller, *args, **kwargs)
        except BaseException:
            # The write may have committed before the failure. An error response carries no
            # background tasks, so its triggers and push run now, bounded, before it goes out.
            await handle_ticket_writes(None, push, changes)
            raise
    await handle_ticket_writes(background, push, changes)
    return result


async def handle_ticket_writes(
    background: BackgroundTasks | None,
    push: Any,
    changes: list[TicketActivityChange],
) -> None:
    """Push *changes* and, without a ticket listener, record their triggers.

    With *background*, both run after the response, in that request's background tasks;
    without it they run now, bounded, for a caller whose request is still open. A
    push-only change is pushed and records no trigger.
    """
    if not changes:
        return
    recordable = [change for change in changes if not change.push_only]
    record = bool(recordable) and session_triggers.records_ticket_writes()
    if background is None:
        if record:
            await _record_triggers(recordable)
        if push is not None:
            await push.after_write(list(changes))
        return
    if record:
        background.add_task(_record_triggers, recordable)
    if push is not None:
        background.add_task(push.after_write, list(changes))


def create_ticket_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    person = Annotated[FactoryCaller, Depends(gate(access, human_only=True))]
    manager = Annotated[
        FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE, human_only=True))
    ]
    editor = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_EDIT))]
    tickets_path = "/projects/{project_id}/tickets"
    ticket_path = tickets_path + "/{ticket_id}"

    async def run(
        request: Request,
        caller: FactoryCaller,
        action: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        factory = factory_for(request, caller.project.user_id)
        return await asyncio.to_thread(action, factory, caller, *args, **kwargs)

    @router.post(
        tickets_path + ":delete-all",
        description=(
            "Preview or delete several short batches, for a human owner or Manager. "
            "Repeat until remaining is zero before deleting a Factory project. "
            f"Each transaction removes at most {DELETE_BATCH:,} rows; requests stop after "
            f"{DELETE_BATCHES_PER_REQUEST} batches or about {DELETE_REQUEST_SECONDS:g} seconds. "
            "dry_run never changes data."
        ),
    )
    async def delete_all_tickets(
        request: Request, project_id: str, dry_run: bool = False
    ) -> dict[str, int]:
        """Preview or delete several short batches, for a human owner or Manager.

        Repeat until ``remaining`` is zero before DELETE of a Factory project.
        Each transaction uses the ticket store's ``DELETE_BATCH`` row limit. Stop
        after ``DELETE_BATCHES_PER_REQUEST`` batches or ``DELETE_REQUEST_SECONDS``
        seconds, checked between transactions. Earlier batches stay committed if
        a later one fails. ``dry_run`` never changes data.
        """
        caller = await require_project(request, project_id, access, cleanup=True)
        factory = request.app.state.factory

        def clear() -> dict[str, int]:
            if "factory" not in caller.project.config:
                return {"deleted": 0, "removed_rows": 0, "remaining": 0}
            if dry_run:
                return {
                    "deleted": 0,
                    "removed_rows": 0,
                    "remaining": factory.tickets.count_project_tickets(project_id),
                }
            # Turning Factory off and each batch commit on their own and survive a later
            # failure, so open panels on the project reread once however this ends.
            try:
                if caller.is_owner:
                    factory.settings.disable_for_cleanup(project_id, actor_user_id=caller.user_id)
                started = time.monotonic()
                progress = {"deleted": 0, "removed_rows": 0, "remaining": 0}
                for _ in range(DELETE_BATCHES_PER_REQUEST):
                    batch = factory.tickets.delete_project_ticket_batch(project_id)
                    progress["deleted"] += batch["deleted"]
                    progress["removed_rows"] += batch["removed_rows"]
                    progress["remaining"] = batch["remaining"]
                    if (
                        batch["remaining"] == 0
                        or time.monotonic() - started >= DELETE_REQUEST_SECONDS
                    ):
                        break
                return progress
            finally:
                factory.ticket_activity_hinted(caller.project.id)

        return await asyncio.to_thread(clear)

    @router.get(tickets_path)
    async def list_tickets(
        request: Request,
        caller: reader,
        stage_id: StageFilter = None,
        order: Literal["newest", "priority"] = "newest",
        owner: OwnerFilter = None,
        priority: PriorityFilter = None,
        q: str | None = None,
        kind: Annotated[
            str | None, Query(max_length=64, description="The indexed kind ID" + _EMPTY_HINT)
        ] = None,
        needs: NeedsFilter | None = None,
        after: Cursor = None,
        limit: int = Query(default=TICKET_PAGE, ge=1, le=TICKET_PAGE_MAX),
        completed_since: int | None = Query(default=None, ge=0, le=COMPLETED_SINCE_MAX),
    ) -> dict[str, Any]:
        """The project's tickets, newest first, optionally in one stage.

        ``priority`` repeats integer levels 0 through 4; it requires a stage and
        excludes Owner, Kind and search. Applied levels are echoed in the response.
        ``order=priority`` requires a stage and no filters except priority levels.
        Levels 1 through 4 precede 0, newest first within each level. Cursors cannot
        cross between orders.

        *completed_since* (Unix seconds) keeps tickets that finished at or after it, a
        bounded scan at a time. ``owner`` filters instead: given empty, it selects tickets
        without an owner; otherwise it matches exactly. The two don't combine (400). A
        cursor from a different owner or stage is refused (400), and an owner filter gets
        409 where the database doesn't compare owner ids exactly.

        ``needs=input`` selects open asks; ``needs=you`` selects asks routed to the
        authenticated viewer, excluding their own questions. These combine with stage
        and owner, but not completed_since. ``kind`` selects a kind lane; empty selects
        No kind. Kind can combine with owner or needs through the same bounded scan.
        Reads examine at most 500 candidates; an empty page can still have a continuation
        cursor. Action cursors bind the viewer, filters and endpoint.
        """
        if priority is not None and q is not None:
            raise HTTPException(400, "Clear search to filter by priority")
        page = await run(
            request,
            caller,
            tickets.list_tickets,
            stage_id=stage_id,
            order=order,
            owner=_owners(owner),
            kind=kind,
            priority=priority,
            after=after,
            limit=limit,
            completed_since=completed_since,
            needs=needs,
        )
        factory = factory_for(request, caller.project.user_id)
        page = await asyncio.to_thread(enrich_ticket_page, factory, caller, access, page)
        listing = _listing(page, owner, priority)
        if kind is not None:
            listing.update(group="kind", value=kind)
        return listing

    @router.post(tickets_path)
    async def create_ticket(
        request: Request, background: BackgroundTasks, body: TicketCreate, caller: editor
    ) -> dict[str, Any]:
        """File a ticket, with any labels, related tickets or later stage (Editor)."""
        fields = body.model_dump()
        return await run_write(background, request, caller, tickets.create_ticket, **fields)

    # Before the ticket routes, so these sub-paths aren't read as ticket ids.
    @router.get(tickets_path + "/stalled")
    async def list_stalled_tickets(
        request: Request,
        caller: reader,
        stage_id: StageFilter = None,
        after: Cursor = None,
        limit: int = Query(default=TICKET_PAGE, ge=1, le=TICKET_PAGE_MAX),
    ) -> dict[str, Any]:
        """List unheld tickets whose board stall clock has elapsed, newest filed first.

        A match is a snapshot, not a claim. Recheck ownership and live work before
        dispatching. The limit bounds tickets examined, so follow next_cursor even
        on an empty page. Unavailable activity or session reads return 503.
        """
        page = await run(
            request, caller, tickets.list_tickets, stage_id=stage_id, after=after, limit=limit
        )
        factory = factory_for(request, caller.project.user_id)
        return _listing(
            await asyncio.to_thread(
                enrich_ticket_page, factory, caller, access, page, stalled_only=True
            )
        )

    @router.get(tickets_path + "/search")
    async def search_tickets(
        request: Request,
        caller: reader,
        q: str = Query(min_length=1, max_length=_QUERY_MAX_CHARS),
        needs: NeedsFilter | None = None,
        owner: OwnerFilter = None,
        priority: PriorityFilter = None,
        stage_id: StageFilter = None,
        after: Cursor = None,
        limit: int = Query(default=tickets.SEARCH_PAGE_DEFAULT, ge=1, le=TICKET_PAGE_MAX),
    ) -> dict[str, Any]:
        """Tickets whose title or description holds every word of ``q``, newest first.

        Each call reads a bounded window of tickets; ``next_cursor`` continues the search.
        """
        if priority is not None:
            raise HTTPException(400, "Clear search to filter by priority")
        page = await run(
            request,
            caller,
            tickets.search_tickets,
            q,
            needs=needs,
            owner=_owners(owner),
            stage_id=stage_id,
            after=after,
            limit=limit,
        )
        return _listing(page, owner)

    @router.get(tickets_path + "/summary")
    async def ticket_summary(
        request: Request,
        caller: reader,
        needs: NeedsFilter | None = None,
        owner: OwnerFilter = None,
        priority: PriorityFilter = None,
        kind: str | None = None,
        group: str | None = None,
        q: str | None = Query(default=None, max_length=_QUERY_MAX_CHARS),
    ) -> dict[str, Any]:
        """How many tickets each stage holds, counted up to a bound per stage, with the
        delivered and cancelled totals of the end stages.

        With ``needs``, ``owner`` or ``q``, all stages share a 500-candidate budget.
        ``complete=true`` proves an exact count; ``count=100, more=true`` proves
        at least 101 matches. Otherwise ``count=null, complete=false`` means unknown.
        Unfiltered summaries retain their existing 500 cap per stage.
        """
        if priority is not None and (kind is not None or group is not None):
            raise HTTPException(400, "Clear Kind and Group by to filter by priority")
        page = await run(
            request,
            caller,
            tickets.ticket_summary,
            needs=needs,
            owner=_owners(owner),
            query=q,
            priority=priority,
        )
        return {**page, **_owner_echo(owner), **_priority_echo(priority)}

    @router.get(tickets_path + "/lanes")
    async def ticket_lanes(
        request: Request,
        caller: reader,
        group: Group,
        after: Annotated[
            str | None,
            Query(
                max_length=_LANE_CURSOR_MAX_CHARS,
                description="A previous page's next_cursor, for the same group",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """One page of the board's lanes when it groups by ``group``: the values tickets
        hold, ``next_cursor`` resuming past them, and on the last page an empty,
        ``no_value`` lane for tickets without one. Owner lanes are refused (409) where the
        database doesn't compare owner ids exactly."""
        return await run(request, caller, tickets.ticket_lanes, group, after=after)

    @router.get(tickets_path + "/counts")
    async def ticket_counts(
        request: Request,
        caller: reader,
        filters: Annotated[TicketCountsQuery, Query()],
    ) -> dict[str, Any]:
        """How many tickets each ``value`` lane of ``group`` holds in each stage, counted
        up to a bound per cell; an empty ``value`` counts tickets without one.
        With ``priority`` instead of ``group`` and ``value``, returns stage totals for
        those levels, capped at 100, and echoes ``applied_priorities``. Owner counts
        are refused (409) where the database doesn't compare owner ids exactly.

        ``needs``, ``owner`` and ``q`` use the same predicates as listing and search.
        All requested cells share 500 candidates: counts are exact when complete,
        capped at 100 only after 101 matches, or null when the total is unknown.
        """
        if filters.priority is not None:
            if filters.group is not None or filters.values is not None or filters.kind is not None:
                raise HTTPException(400, "Clear Group by to filter by priority")
            page = await run(
                request,
                caller,
                tickets.ticket_summary,
                needs=filters.needs,
                owner=_owners(filters.owner),
                query=filters.q,
                priority=filters.priority,
                cap=tickets.FILTER_COUNT_MAX,
            )
            return {**page, **_priority_echo(filters.priority)}
        page = await run(
            request,
            caller,
            tickets.ticket_counts,
            filters.group,
            filters.values,
            needs=filters.needs,
            owner=_owners(filters.owner),
            query=filters.q,
        )
        return {**page, **_owner_echo(filters.owner)}

    @router.get(tickets_path + "/owner-candidates")
    async def list_owner_candidates(
        request: Request,
        caller: manager,
        after: str | None = Query(None, max_length=1024),
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await run(request, caller, tickets.owner_candidates, after=after, limit=limit)

    @router.post(ticket_path + "/owner")
    async def reassign_ticket_owner(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        body: TicketOwnerChange,
        caller: manager,
    ) -> dict[str, Any]:
        return await run_write(
            background, request, caller, tickets.reassign_owner, ticket_id, **body.model_dump()
        )

    @router.get(tickets_path + "/numbers/{ticket_ref}")
    async def get_ticket_by_number(
        request: Request, ticket_ref: TicketNumberReference, caller: reader
    ) -> dict[str, Any]:
        """Resolve a T-number only inside the already-authorized project."""
        return await run(request, caller, tickets.get_ticket_by_number, ticket_ref)

    @router.get(ticket_path)
    async def get_ticket(request: Request, ticket_id: TicketId, caller: reader) -> dict[str, Any]:
        """One ticket, with its open ask."""
        return await run(request, caller, tickets.get_ticket, ticket_id)

    @router.get(ticket_path + "/final-result")
    async def final_result(
        request: Request, ticket_id: TicketId, caller: reader
    ) -> dict[str, Any]:
        """The current completion's final update, or an explicit bounded-read status."""
        return await run(request, caller, tickets.final_result, ticket_id)

    @router.patch(ticket_path)
    async def update_ticket(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        body: TicketEdit,
        caller: editor,
    ) -> dict[str, Any]:
        """Edit, move, label and comment on a ticket at once (Editor).

        Sign-offs need their giver: ``product-ok``, ``risk-ok`` and ``push-ok`` a
        Manager in person, ``owner-ok`` the owner in person or on a team project a
        Manager in person, and ``approved`` a Manager in person or one of its reviewers
        acting for an owner or Manager.
        """
        fields = body.model_dump(exclude_unset=True)
        return await run_write(
            background, request, caller, tickets.update_ticket, ticket_id, **fields
        )

    @router.post(ticket_path + "/comments")
    async def comment_on_ticket(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        body: CommentCreate,
        caller: editor,
    ) -> dict[str, Any]:
        """Comment on a ticket, or post its final update (Editor)."""
        return await run_write(
            background, request, caller, tickets.comment_on_ticket, ticket_id, **body.model_dump()
        )

    @router.get(ticket_path + "/events")
    async def list_events(
        request: Request,
        ticket_id: TicketId,
        caller: reader,
        after: Cursor = None,
        newest_first: bool = False,
        since_position: int | None = Query(default=None, ge=0, le=2**31 - 1),
        before_position: int | None = Query(default=None, ge=1, le=2**31 - 1),
        limit: int = Query(default=TICKET_PAGE, ge=1, le=EVENT_PAGE_MAX),
    ) -> dict[str, Any]:
        """Activity between exclusive position bounds; *newest_first* pages backwards."""
        page = await run(
            request,
            caller,
            tickets.list_events,
            ticket_id,
            after=after,
            since_position=since_position,
            before_position=before_position,
            limit=limit,
            newest_first=newest_first,
        )
        return _listing(page)

    @router.get(ticket_path + "/sign-offs")
    async def get_sign_offs(
        request: Request, ticket_id: TicketId, caller: reader
    ) -> dict[str, Any]:
        """Pending requirements and eligibility; stored commit SHAs are unverified."""
        return await run(request, caller, sign_off_actions.get_sign_offs, ticket_id)

    @router.post(ticket_path + "/sign-offs")
    async def approve_sign_off(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        body: TicketSignOff,
        caller: person,
    ) -> dict[str, Any]:
        """Give a ticket-wide sign-off under the existing label policy; stale views get 409."""
        return await run_write(
            background,
            request,
            caller,
            sign_off_actions.approve_sign_off,
            ticket_id,
            **body.model_dump(),
        )

    @router.get(ticket_path + "/pull-requests")
    async def list_pull_requests(
        request: Request, ticket_id: TicketId, caller: reader, after: Cursor = None
    ) -> dict[str, Any]:
        """One page of the ticket's linked pull requests, newest first, without reading
        GitHub; ``next_cursor`` continues with older ones."""
        page = await run(request, caller, tickets.pull_requests, ticket_id, after=after)
        return _listing(page)

    @router.get(ticket_path + "/pull-requests/status")
    async def pull_request_statuses(
        request: Request, ticket_id: TicketId, caller: person, after: Cursor = None
    ) -> dict[str, Any]:
        """Live state and CI for a person, on the linked listing page at the same cursor.

        GitHub uses the caller's connection or public reads; GitLab reads only public
        MRs on configured instances. Neither provider receives the other's credentials.
        """
        linked = await run(request, caller, tickets.pull_requests, ticket_id, after=after)
        urls = [pr["url"] for pr in linked["data"]]
        github_urls = [url for url in urls if github_pr_status.is_github_pull_request(url)]

        async def github() -> list[dict[str, Any]]:
            if not github_urls:
                return []
            scope, token = await github_pr_status.viewer_credential(
                request.app.state, caller.user_id
            )
            return await github_pr_status.pull_request_statuses(
                github_urls, scope=scope, token=token
            )

        batches = await asyncio.gather(
            github(), gitlab_status.pull_request_statuses(urls), return_exceptions=True
        )
        by_url = {
            status["url"]: status
            for batch in batches
            if isinstance(batch, list)
            for status in batch
        }
        for batch, provider_urls in zip(
            batches, (github_urls, [url for url in urls if url not in github_urls]), strict=True
        ):
            if isinstance(batch, BaseException):
                reason = "timeout" if isinstance(batch, TimeoutError) else "provider_error"
                for url in provider_urls:
                    by_url[url] = {"url": url, "availability": "unavailable", "reason": reason}
        statuses = [by_url[url] for url in urls if url in by_url]
        return {"object": "list", "data": statuses}

    @router.get(ticket_path + "/sessions")
    async def list_sessions(
        request: Request,
        ticket_id: TicketId,
        caller: reader,
        after: Cursor = None,
        limit: int = Query(default=TICKET_PAGE, ge=1, le=TICKET_PAGE_MAX),
        names: bool = False,
    ) -> dict[str, Any]:
        """The sessions linked to a ticket. *names* adds each one's card name and role id,
        both null and ``redacted`` true for a session the caller can't read."""
        page = await run(
            request, caller, tickets.list_sessions, ticket_id, after=after, limit=limit
        )
        if names:
            factory = factory_for(request, caller.project.user_id)
            page = await asyncio.to_thread(name_linked_sessions, factory, caller, access, page)
        return _listing(page)

    @router.put(ticket_path + "/sessions/{session_id}")
    async def link_session(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        session_id: SessionId,
        body: SessionLink,
        caller: editor,
    ) -> dict[str, Any]:
        """Link a session to a ticket, or change what it did there (Editor)."""
        return await run_write(
            background,
            request,
            caller,
            tickets.link_session,
            ticket_id,
            session_id,
            involvement=body.involvement,
        )

    @router.delete(ticket_path + "/sessions/{session_id}")
    async def unlink_session(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        session_id: SessionId,
        caller: editor,
    ) -> dict[str, Any]:
        """Unlink a session from a ticket (Editor)."""
        removed = await run_write(
            background, request, caller, tickets.unlink_session, ticket_id, session_id
        )
        return {"removed": removed}

    @router.get(ticket_path + "/related")
    async def related_tickets(
        request: Request,
        ticket_id: TicketId,
        caller: reader,
        after: Cursor = None,
        limit: int = Query(default=TICKET_PAGE, ge=1, le=TICKET_PAGE_MAX),
    ) -> dict[str, Any]:
        """One page of the existing tickets a ticket lists as related."""
        page = await run(
            request, caller, tickets.related_tickets, ticket_id, after=after, limit=limit
        )
        return _listing(page)

    @router.post(ticket_path + "/seen")
    async def mark_seen(
        request: Request,
        background: BackgroundTasks,
        ticket_id: TicketId,
        body: SeenMark,
        caller: person,
    ) -> dict[str, Any]:
        """Record that the caller, in person, has read a ticket up to ``position``."""
        return await run_write(
            background, request, caller, inbox.mark_seen, ticket_id, body.position
        )

    @router.get("/projects/{project_id}/read-state")
    async def read_state(
        request: Request,
        caller: reader,
        filters: Annotated[ReadStateQuery, Query()],
    ) -> dict[str, Any]:
        """Which of a page of the board's tickets have activity the caller hasn't read."""
        if filters.priority is not None and filters.q is not None:
            raise HTTPException(400, "Clear search to filter by priority")
        page = await run(
            request,
            caller,
            inbox.read_state,
            stage_id=filters.stage_id,
            priority=filters.priority,
            order=filters.order,
            needs=filters.needs,
            owner=_owners(filters.owner),
            kind=filters.kind,
            after=filters.after,
            limit=filters.limit,
        )
        return _listing(page, priority=filters.priority)

    return router
