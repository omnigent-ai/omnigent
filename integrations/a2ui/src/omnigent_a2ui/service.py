"""Accepting A2UI surface batches into the registry and the transcript.

A render validates the batch against the session's live surfaces, then writes in
two steps: the registry commits each affected instance's new revision as
pending (plus any waiter, through ``waiter_hook``), and only then is each
instance's ``a2ui_surface_mutation`` item appended under a stable id and the
revision marked committed. A retry with the same ``op_id`` repeats the second
step without duplicating items, so a lost acknowledgement is harmless.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import uuid
import weakref
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

import sqlalchemy.orm

from omnigent.db.db_models import (
    A2UI_PRODUCER_NAME_MAX_CHARS,
    A2UI_TITLE_MAX_CHARS,
)
from omnigent.entities import A2uiProducerData, A2uiSurfaceMutationData, NewConversationItem
from omnigent.entities.conversation import ConversationItem
from omnigent.runtime import session_stream
from omnigent.server.schemas import OutputItemDoneEvent
from omnigent.stores import ConversationStore
from omnigent.util.uuid import normalize_uuid
from omnigent_a2ui.protocol import (
    CATALOG_ID,
    LIMIT_EXCEEDED,
    MAX_ACTIVE_SURFACES_PER_SESSION,
    MAX_MUTATIONS_PER_MINUTE,
    MCP_SURFACE_ID_PREFIX,
    VALIDATION_FAILED,
    A2uiValidationError,
    ComponentIndex,
    SurfaceState,
    apply_batch,
    build_component_index,
    mcp_surface_prefix,
    message_target,
    surface_state_from_json,
    surface_state_to_json,
    surface_title,
)
from omnigent_a2ui.stores.surface_store import (
    A2uiSurfaceStore,
    SurfaceConflictError,
    SurfaceOp,
    SurfaceQuotaError,
    SurfaceRateError,
    SurfaceRow,
    SurfaceTooLargeError,
    check_row_sizes,
)

_logger = logging.getLogger(__name__)

WAIT_UNREACHABLE = "WAIT_UNREACHABLE"
# Stored with each instance for retry detection, so it must stay short.
MAX_OP_ID_LENGTH = 128
# ASCII keeps 50 of them within the instance's stored op list.
_OP_ID = re.compile(rf"[\x21-\x7e]{{1,{MAX_OP_ID_LENGTH}}}")
OP_REUSED_MESSAGE = "op_id reused with different messages"
# Most of a session's open surfaces MCP may hold, one tool result's worth.
MAX_MCP_SURFACES_PER_SESSION = 8
# Most of a session's changes a minute MCP may use, so the agent always keeps the rest.
MAX_MCP_CHANGES_PER_MINUTE = MAX_MUTATIONS_PER_MINUTE // 2

WaiterHook = Callable[[sqlalchemy.orm.Session, list[str]], str]
# Called inside step 1's transaction with the affected instance_ids (items don't exist yet);
# plan 3's hook inserts the waiter row and returns its waiter_id. A replayed transaction
# calls it again, so it must do database work only; the last call's id is kept.


@dataclass(frozen=True)
class Producer:
    kind: Literal["tool", "mcp"]
    name: str


@dataclass(frozen=True)
class AcceptedSurface:
    surface_id: str
    instance_id: str
    revision: int
    item_id: str


def stable_item_id(session_id: str, instance_id: str, revision: int) -> str:
    """The id of an instance's mutation item at ``revision``; appends dedupe on it.

    Both ids are hashed in canonical form, so any UUID spelling gives the same id.
    """
    key = f"{normalize_uuid(session_id)}:a2ui:{normalize_uuid(instance_id)}:{revision}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def fingerprint(payload: Any) -> str:
    """Digest of ``payload`` as canonical JSON, which a retry of its op must repeat.

    Truncated to 128 bits to keep the per-instance list of ops small.
    """
    try:
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise A2uiValidationError(VALIDATION_FAILED, f"messages must be JSON: {exc}") from exc
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _canonical(session_id: str) -> str:
    """``session_id`` as bare hex, the key the transcript and event stream use."""
    return cast(str, normalize_uuid(session_id))  # None only for a None id


def _check_retry(op: SurfaceOp, expected: str) -> None:
    """Refuse an ``op_id`` reused for a different request."""
    if op.fingerprint is not None and op.fingerprint != expected:
        raise A2uiValidationError(VALIDATION_FAILED, OP_REUSED_MESSAGE)


def _messages_by_surface(messages: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Each surface's messages in batch order, surfaces in order of first appearance.

    Skips a malformed message, which validating the batch reports with its position.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for message in messages if isinstance(messages, list) else ():
        with contextlib.suppress(A2uiValidationError):
            grouped.setdefault(message_target(message)[1], []).append(message)
    return grouped


def _check_producer(messages: Any, producer: Producer, op_id: Any) -> None:
    if not isinstance(op_id, str) or not _OP_ID.fullmatch(op_id):
        raise A2uiValidationError(
            VALIDATION_FAILED, f"op_id must be 1-{MAX_OP_ID_LENGTH} printable ASCII characters"
        )
    if not isinstance(messages, list):
        return
    for position, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        for operation, body in message.items():
            surface_id = body.get("surfaceId") if isinstance(body, dict) else None
            if isinstance(surface_id, str):
                _check_owner(surface_id, producer, f"/{position}/{operation}/surfaceId")


def _check_owner(surface_id: str, producer: Producer, path: str = "") -> None:
    """Refuse an id the producer may not write: ``mcp:`` ids are MCP's, each server's its own."""
    if producer.kind == "tool" and surface_id.startswith(MCP_SURFACE_ID_PREFIX):
        raise _reserved_for_mcp(surface_id, path)
    prefix = mcp_surface_prefix(producer.name)
    if producer.kind == "mcp" and not surface_id.startswith(prefix):
        raise A2uiValidationError(
            VALIDATION_FAILED,
            f"MCP server {producer.name!r} may only use surface ids starting with {prefix!r}",
            surface_id=surface_id,
            path=path,
        )


def _check_keep_open(surface_ids: Collection[str], producer: Producer) -> None:
    """Only an MCP producer keeps surfaces open past its cap, and only its own."""
    for surface_id in surface_ids:
        if producer.kind != "mcp":
            raise A2uiValidationError(
                VALIDATION_FAILED,
                "only an MCP producer may keep surfaces open",
                surface_id=surface_id,
            )
        _check_owner(surface_id, producer)


def _mcp_evictions(
    live: dict[str, SurfaceRow], creating: int, keep_open: Collection[str]
) -> list[SurfaceRow]:
    """The oldest live MCP instances to close so ``creating`` more fit MCP's cap.

    :raises A2uiValidationError: ``LIMIT_EXCEEDED`` when the cap can't be met
        without closing a surface in ``keep_open``.
    """
    mcp_rows = [row for row in live.values() if row.producer_kind == "mcp"]
    excess = len(mcp_rows) + creating - MAX_MCP_SURFACES_PER_SESSION
    if excess <= 0:
        return []
    candidates = [row for row in mcp_rows if row.surface_id not in keep_open]
    if len(candidates) < excess:
        raise A2uiValidationError(
            LIMIT_EXCEEDED,
            f"MCP surfaces may fill at most {MAX_MCP_SURFACES_PER_SESSION} of a session's"
            " open surfaces, and this call's own already do",
        )
    return candidates[:excess]


def _reserved_for_mcp(surface_id: str, path: str = "") -> A2uiValidationError:
    return A2uiValidationError(
        VALIDATION_FAILED,
        f"surface ids starting with {MCP_SURFACE_ID_PREFIX!r} are reserved for MCP",
        surface_id=surface_id,
        path=path,
    )


def _too_large(rows: list[SurfaceRow], exc: SurfaceTooLargeError) -> A2uiValidationError:
    surface_id = next((row.surface_id for row in rows if row.instance_id == exc.instance_id), None)
    return A2uiValidationError(
        LIMIT_EXCEEDED,
        f"surface {surface_id!r} would store {exc.stored} bytes, over the"
        f" {exc.limit}-byte limit for a surface's components and data model; split it"
        " into smaller surfaces, shorten its text, or remove components it no longer"
        " draws",
        surface_id=surface_id,
    )


def _expired(surface_id: str) -> A2uiValidationError:
    return A2uiValidationError(
        VALIDATION_FAILED,
        "this change took too long to save and expired; retry the call",
        surface_id=surface_id,
    )


def _landed_op(item: ConversationItem) -> str | None:
    return item.data.op_id if isinstance(item.data, A2uiSurfaceMutationData) else None


def _staging_op(row: SurfaceRow) -> str | None:
    """The op that staged ``row``'s latest revision."""
    return next((op.op_id for op in row.ops if op.revision == row.revision), None)


def _landed_first(surface_id: str) -> A2uiValidationError:
    return A2uiValidationError(
        VALIDATION_FAILED,
        f"another change to surface {surface_id!r} landed first; retry the call",
        surface_id=surface_id,
    )


def _rate_limited() -> A2uiValidationError:
    return A2uiValidationError(
        LIMIT_EXCEEDED, "too many surface changes in the last minute; retry shortly"
    )


def _pending_conflict(surface_id: str) -> A2uiValidationError:
    return A2uiValidationError(
        VALIDATION_FAILED,
        f"an earlier change to surface {surface_id!r} is still being saved;"
        " retry in a few minutes",
        surface_id=surface_id,
    )


class A2uiService:
    """Accepts, closes and lists a session's A2UI surfaces."""

    def __init__(
        self, *, surface_store: A2uiSurfaceStore, conversation_store: ConversationStore
    ) -> None:
        self._surfaces = surface_store
        self._conversations = conversation_store
        # One write at a time per session in this process; across processes the
        # store locks the session's head row while staging.
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def _lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def accept_render(
        self,
        *,
        session_id: str,
        messages: list[dict],
        op_id: str,
        producer: Producer,
        owner_invocation_id: str | None,
        waiter_hook: WaiterHook | None = None,
        keep_open: Collection[str] = (),
    ) -> tuple[list[AcceptedSurface], str | None]:
        """Validate and record a batch; returns the surfaces it changed and any waiter id.

        An MCP batch replaces the live instances of the surfaces it writes, and
        closes the oldest MCP surfaces past ``MAX_MCP_SURFACES_PER_SESSION``.
        Either closes only once the batch has passed every check. MCP batches
        together use at most ``MAX_MCP_CHANGES_PER_MINUTE`` of the minute's changes.

        :param keep_open: Surfaces of the MCP producer that the cap must not close,
            such as those the same tool call already rendered.
        :raises A2uiValidationError: When the batch is invalid, over a limit, or
            ``waiter_hook`` is set without a reachable unconditional Button.
        """
        session_id = _canonical(session_id)
        _check_producer(messages, producer, op_id)
        _check_keep_open(keep_open, producer)
        # Changes this minute the call must leave unused, for the agent.
        keep_free = (
            MAX_MUTATIONS_PER_MINUTE - MAX_MCP_CHANGES_PER_MINUTE if producer.kind == "mcp" else 0
        )
        request = fingerprint(messages)
        lock = self._lock(session_id)
        async with lock:
            retried = await self._retry_render(
                session_id, messages, op_id, request, owner_invocation_id
            )
            if retried is not None:
                return retried
            live = await self._live_rows(session_id)
            grouped = _messages_by_surface(messages)
            closing = (
                [live.pop(surface_id) for surface_id in grouped if surface_id in live]
                if producer.kind == "mcp"
                else []
            )
            if producer.kind == "mcp":
                closing += _mcp_evictions(live, len(grouped), keep_open)
            for row in [*closing, *(live.get(surface_id) for surface_id in grouped)]:
                if row is not None and row.pending:
                    raise _pending_conflict(row.surface_id)
            # Closing counts as a change too, and MCP keeps clear of the agent's share.
            await self._check_rate(session_id, len(closing) + len(grouped), keep_free)
            states = {
                row.surface_id: surface_state_from_json(row.state_json) for row in live.values()
            }
            new_states = await asyncio.to_thread(apply_batch, messages, states)
            if waiter_hook is not None:
                for surface_id in grouped:
                    if not build_component_index(
                        new_states[surface_id]
                    ).has_reachable_unconditional_button():
                        raise A2uiValidationError(
                            WAIT_UNREACHABLE,
                            "wait=true needs a Button with an event action reachable from root"
                            " outside any List template",
                            surface_id=surface_id,
                        )
            rows = [
                self._staged_row(
                    session_id,
                    surface_id,
                    live.get(surface_id),
                    new_states[surface_id],
                    SurfaceOp(op_id=op_id, revision=0, fingerprint=request),
                    producer,
                    messages,
                )
                for surface_id in grouped
            ]
            waiter_ids: list[str] = []

            def hook(session: sqlalchemy.orm.Session) -> None:
                if waiter_hook is None:
                    return
                instance_ids = [row.instance_id for row in rows]
                waiter_id = waiter_hook(session, instance_ids)
                self._surfaces.attach_waiter(session, session_id, instance_ids, op_id, waiter_id)
                # A replayed transaction runs the hook again; keep only this attempt's id.
                waiter_ids[:] = [waiter_id]

            if closing:
                # Staging checks this too, but only after the closes below.
                try:
                    await asyncio.to_thread(check_row_sizes, rows)
                except SurfaceTooLargeError as exc:
                    raise _too_large(rows, exc) from exc
            for position, row in enumerate(closing):
                # Keep the rest of this call's changes within the minute's limit.
                reserve = keep_free + len(closing) - position - 1 + len(rows)
                await self._close_row(session_id, row, f"{op_id}:close{position}", reserve)
            await self._stage(session_id, rows, hook, keep_free)
            accepted = await self._publish_all(
                session_id,
                [(row, grouped[row.surface_id]) for row in rows],
                op_id=op_id,
                owner_invocation_id=owner_invocation_id,
            )
            return accepted, (waiter_ids[0] if waiter_ids else None)

    async def close_surface(
        self,
        *,
        session_id: str,
        surface_id: str,
        op_id: str,
    ) -> AcceptedSurface:
        """Close the live instance of ``surface_id`` with a ``closed`` mutation item.

        Tools close surfaces here; MCP surfaces close only through MCP renders.

        :raises A2uiValidationError: When no instance of ``surface_id`` is open,
            or it is an ``mcp:`` surface.
        """
        session_id = _canonical(session_id)
        _check_producer([], Producer("tool", ""), op_id)
        request = fingerprint({"closeSurface": surface_id})
        if surface_id.startswith(MCP_SURFACE_ID_PREFIX):
            raise _reserved_for_mcp(surface_id)
        lock = self._lock(session_id)
        async with lock:
            recent = await asyncio.to_thread(self._surfaces.list_recent, session_id)
            for row in recent:
                op = row.op(op_id)
                if op is None:
                    continue
                _check_retry(op, request)
                if row.surface_id == surface_id:
                    [accepted] = await self._publish_all(
                        session_id,
                        [(row, [])],
                        op_id=op_id,
                        owner_invocation_id=None,
                        revision=op.revision,
                        closed=True,
                    )
                    return accepted
            row = (await self._live_rows(session_id)).get(surface_id)
            if row is None:
                raise A2uiValidationError(
                    VALIDATION_FAILED, f"no surface {surface_id!r} is open", surface_id=surface_id
                )
            if row.pending:
                raise _pending_conflict(surface_id)
            return await self._close_row(session_id, row, op_id)

    async def _close_row(
        self, session_id: str, row: SurfaceRow, op_id: str, reserve: int = 0
    ) -> AcceptedSurface:
        """Close a live, settled instance; ``reserve`` changes stay free this minute."""
        request = fingerprint({"closeSurface": row.surface_id})
        staged = self._row_for(
            row,
            row.revision + 1,
            row.state_json,
            row.title,
            SurfaceOp(op_id=op_id, revision=0, fingerprint=request),
        )
        await self._stage(session_id, [staged], None, reserve)
        [accepted] = await self._publish_all(
            session_id, [(staged, [])], op_id=op_id, owner_invocation_id=None, closed=True
        )
        return accepted

    def open_surfaces(self, session_id: str) -> list[dict]:
        """The session's live, visible instances in the snapshot's ``OpenSurface`` shape."""
        session_id = _canonical(session_id)
        return [
            {
                "instance_id": row.instance_id,
                "surface_id": row.surface_id,
                "anchor_item_id": row.anchor_item_id,
                "revision": row.committed_revision,
                "title": row.title,
                "producer": {"kind": row.producer_kind, "name": row.producer_name},
                "interactive": row.interactive,
                "waiter_open": False,
                "action_cursor": 0,
                "consumed_component_ids": [],
            }
            for row in self._surfaces.list_live(session_id)
            if row.committed_revision >= 1 and row.anchor_item_id is not None
        ]

    def instance(self, session_id: str, instance_id: str) -> SurfaceRow | None:
        """The registry row of an instance, live or closed."""
        return self._surfaces.get(_canonical(session_id), instance_id)

    def current_index(
        self, session_id: str, instance_id: str
    ) -> tuple[SurfaceRow, ComponentIndex] | None:
        """The instance and the component index of its committed revision."""
        row = self.instance(session_id, instance_id)
        if row is None or row.committed_state_json is None:
            return None
        return row, build_component_index(surface_state_from_json(row.committed_state_json))

    async def _live_rows(self, session_id: str) -> dict[str, SurfaceRow]:
        """Live rows by ``surface_id``, after settling the pending revisions that can be.

        A pending revision whose item already landed (its commit failed) is
        committed; one whose item never landed is rolled back once stale.
        """
        live = await asyncio.to_thread(self._surfaces.live_by_surface_id, session_id)
        pending = [row for row in live.values() if row.pending]
        if not pending:
            return live
        for row in pending:
            item_id = stable_item_id(session_id, row.instance_id, row.revision)
            item = await asyncio.to_thread(self._conversations.get_item, session_id, item_id)
            if item is None:
                await asyncio.to_thread(
                    self._surfaces.rollback_stale_pending, session_id, row.instance_id
                )
                continue
            if _landed_op(item) != _staging_op(row):
                await self._adopt_landed(session_id, row, item)
                continue
            closed = isinstance(item.data, A2uiSurfaceMutationData) and item.data.closed
            await asyncio.to_thread(
                self._surfaces.commit_revision,
                session_id,
                row.instance_id,
                row.revision,
                item.id if row.revision == 1 else None,
                closed=closed,
            )
        return await asyncio.to_thread(self._surfaces.live_by_surface_id, session_id)

    async def _retry_render(
        self,
        session_id: str,
        messages: list[dict],
        op_id: str,
        request: str,
        owner_invocation_id: str | None,
    ) -> tuple[list[AcceptedSurface], str | None] | None:
        recent = await asyncio.to_thread(self._surfaces.list_recent, session_id)
        matches = [(row, op) for row in recent if (op := row.op(op_id)) is not None]
        if not matches:
            return None
        for _, op in matches:
            _check_retry(op, request)
        grouped = _messages_by_surface(messages)
        order = {surface_id: position for position, surface_id in enumerate(grouped)}
        accepted: list[AcceptedSurface] = []
        # In the call's order, as its first attempt answered.
        for row, op in sorted(matches, key=lambda match: order.get(match[0].surface_id, -1)):
            accepted += await self._publish_all(
                session_id,
                [(row, grouped.get(row.surface_id, []))],
                op_id=op_id,
                owner_invocation_id=owner_invocation_id,
                revision=op.revision,
            )
        # A member whose change expired, or fell out of the retry window, isn't
        # saved; say so rather than report the rest as the whole call.
        saved = {row.surface_id for row, _ in matches}
        lost = [surface_id for surface_id in grouped if surface_id not in saved]
        if lost:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"this call was only partly saved: the changes to {', '.join(lost)} were"
                " not; send those surfaces' messages again in a new call",
                surface_id=lost[0],
            )
        waiter_id = next((op.waiter_id for _, op in matches if op.waiter_id), None)
        return accepted, waiter_id

    def _staged_row(
        self,
        session_id: str,
        surface_id: str,
        existing: SurfaceRow | None,
        state: SurfaceState,
        op: SurfaceOp,
        producer: Producer,
        messages: list[dict],
    ) -> SurfaceRow:
        """The row staging ``op``, whose revision is set here."""
        if existing is not None:
            return self._row_for(
                existing, existing.revision + 1, surface_state_to_json(state), existing.title, op
            )
        return SurfaceRow(
            session_id=session_id,
            instance_id=uuid.uuid4().hex,
            surface_id=surface_id,
            status="live",
            revision=1,
            committed_revision=0,
            producer_kind=producer.kind,
            producer_name=producer.name[:A2UI_PRODUCER_NAME_MAX_CHARS],
            title=surface_title(messages, surface_id)[:A2UI_TITLE_MAX_CHARS],
            anchor_item_id=None,
            state_json=surface_state_to_json(state),
            committed_state_json=None,
            ops=(replace(op, revision=1),),
            pending_since=None,
            created_at=0,
            closed_at=None,
        )

    @staticmethod
    def _row_for(
        row: SurfaceRow, revision: int, state_json: str, title: str, op: SurfaceOp
    ) -> SurfaceRow:
        return replace(
            row,
            revision=revision,
            state_json=state_json,
            title=title,
            ops=(*row.ops, replace(op, revision=revision)),
        )

    async def _check_rate(self, session_id: str, changes: int, reserve: int = 0) -> None:
        """Refuse a render the rate cap would refuse at staging, before validating it.

        ``reserve`` changes stay free this minute, as at staging.
        """
        try:
            await asyncio.to_thread(
                self._surfaces.check_rate,
                session_id,
                changes,
                MAX_MUTATIONS_PER_MINUTE - reserve,
            )
        except SurfaceRateError as exc:
            raise _rate_limited() from exc

    async def _stage(
        self,
        session_id: str,
        rows: list[SurfaceRow],
        hook: Callable[[sqlalchemy.orm.Session], None] | None,
        reserve: int = 0,
    ) -> None:
        try:
            await asyncio.to_thread(
                self._surfaces.stage,
                session_id,
                rows,
                max_live=MAX_ACTIVE_SURFACES_PER_SESSION,
                max_mutations=MAX_MUTATIONS_PER_MINUTE - reserve,
                in_transaction=hook,
            )
        except SurfaceRateError as exc:
            raise _rate_limited() from exc
        except SurfaceQuotaError as exc:
            raise A2uiValidationError(
                LIMIT_EXCEEDED,
                f"a session can have at most {MAX_ACTIVE_SURFACES_PER_SESSION} open surfaces;"
                " delete one first",
            ) from exc
        except SurfaceTooLargeError as exc:
            raise _too_large(rows, exc) from exc
        except SurfaceConflictError as exc:
            raise A2uiValidationError(
                VALIDATION_FAILED, f"another change to this surface landed first; retry ({exc})"
            ) from exc

    async def _publish_all(
        self,
        session_id: str,
        rows: list[tuple[SurfaceRow, list[dict]]],
        *,
        op_id: str,
        owner_invocation_id: str | None,
        revision: int | None = None,
        closed: bool = False,
    ) -> list[AcceptedSurface]:
        """Append each row's item idempotently, publish new ones, and commit the revisions."""
        accepted: list[AcceptedSurface] = []
        for position, (row, row_messages) in enumerate(rows):
            item_revision = row.revision if revision is None else revision
            # A writer stalled past the stale threshold may have had its revision
            # rolled back and reused; its item must not land under that revision.
            current = await asyncio.to_thread(self._surfaces.get, session_id, row.instance_id)
            op = None if current is None else current.op(op_id)
            if current is None or op is None or op.revision != item_revision:
                raise _expired(row.surface_id)
            try:
                persisted = await self._append(
                    session_id,
                    row,
                    item_revision,
                    row_messages,
                    op_id,
                    owner_invocation_id,
                    closed,
                )
                if persisted.deduplicated and _landed_op(persisted) != op_id:
                    await self._adopt_landed(session_id, current, persisted)
                    raise _landed_first(row.surface_id)
            except Exception:
                if position == 0 and revision is None:  # no member of the op has landed
                    await self._release_unwritten(session_id, rows, op_id)
                raise
            await asyncio.to_thread(
                self._surfaces.commit_revision,
                session_id,
                row.instance_id,
                item_revision,
                persisted.id if item_revision == 1 else None,
                closed=closed,
            )
            accepted.append(
                AcceptedSurface(row.surface_id, row.instance_id, item_revision, persisted.id)
            )
        return accepted

    async def _adopt_landed(
        self, session_id: str, row: SurfaceRow, item: ConversationItem
    ) -> None:
        """Replace ``row``'s pending revision with the one another op's ``item`` records.

        That op's revision was rolled back while its item was still being written.
        Clients fold the item all the same, so the registry takes it, and the change
        pending at that revision is lost.
        """
        data = cast(A2uiSurfaceMutationData, item.data)
        if row.committed_state_json is None:
            return  # a creation's revision is its own op's alone
        try:
            state_json = row.committed_state_json
            if data.messages:
                committed = surface_state_from_json(state_json)
                states = await asyncio.to_thread(
                    apply_batch, data.messages, {row.surface_id: committed}
                )
                state_json = surface_state_to_json(states[row.surface_id])
            await asyncio.to_thread(
                self._surfaces.rollback_stale_pending,
                session_id,
                row.instance_id,
                0,
                op_id=_staging_op(row),
            )
            current = await asyncio.to_thread(self._surfaces.get, session_id, row.instance_id)
            if current is None:
                return
            landed = self._row_for(
                current, row.revision, state_json, current.title, SurfaceOp(data.op_id, 0)
            )
            await asyncio.to_thread(self._surfaces.stage, session_id, [landed])
            await asyncio.to_thread(
                self._surfaces.commit_revision,
                session_id,
                row.instance_id,
                row.revision,
                None,
                closed=data.closed,
            )
        except (A2uiValidationError, SurfaceConflictError):
            # The next write that meets the item tries again.
            _logger.warning(
                "Could not take in item %s of surface %s", item.id, row.instance_id, exc_info=True
            )

    async def _release_unwritten(
        self, session_id: str, rows: list[tuple[SurfaceRow, list[dict]]], op_id: str
    ) -> None:
        """Undo a new op's pending revisions after its first append failed.

        Otherwise each would hold its surface until the stale sweep. A revision whose
        item may have landed stays pending, to be rolled forward. Once a member has
        landed, the caller releases nothing, so a retry of the op completes the rest.
        """
        for row, _ in rows:
            item_id = stable_item_id(session_id, row.instance_id, row.revision)
            try:
                item = await asyncio.to_thread(self._conversations.get_item, session_id, item_id)
                if item is None:
                    await asyncio.to_thread(
                        self._surfaces.rollback_stale_pending,
                        session_id,
                        row.instance_id,
                        0,
                        op_id=op_id,
                    )
            except Exception:
                _logger.warning(
                    "Could not release surface %s of %s",
                    row.instance_id,
                    session_id,
                    exc_info=True,
                )
                return  # the stale sweep releases what's left

    async def _append(
        self,
        session_id: str,
        row: SurfaceRow,
        revision: int,
        messages: list[dict],
        op_id: str,
        owner_invocation_id: str | None,
        closed: bool,
    ) -> ConversationItem:
        stable_id = stable_item_id(session_id, row.instance_id, revision)
        item = NewConversationItem(
            type="a2ui_surface_mutation",
            stable_id=stable_id,
            response_id="a2ui_" + stable_id,
            data=A2uiSurfaceMutationData(
                instance_id=row.instance_id,
                surface_id=row.surface_id,
                revision=revision,
                op_id=op_id,
                owner_invocation_id=owner_invocation_id,
                producer=A2uiProducerData(kind=row.producer_kind, name=row.producer_name),  # type: ignore[arg-type]
                title=row.title,
                catalog_id=CATALOG_ID,
                interactive=row.interactive,
                closed=closed,
                messages=messages,
            ),
        )
        persisted = (await asyncio.to_thread(self._conversations.append, session_id, [item]))[0]
        if not persisted.deduplicated:
            event = OutputItemDoneEvent(
                type="response.output_item.done", item=persisted.to_api_dict()
            )
            session_stream.publish(session_id, event.model_dump())
        return persisted
