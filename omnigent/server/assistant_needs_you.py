"""Needs you for one person, with Otto's flags, snoozes and dismissals applied, and the writes
that set them.

The server builds the list from its sources (:func:`read_needs_you`). Flags join it as a source,
and snoozes and dismissals hide items as the last step, after everything else, so a later filter
can slot in ahead of them. Both go by item id, which changes with each new ask, so a new question
or a new commit to sign shows again.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.runtime import FactoryRuntime
from omnigent.server.assistant_metrics import AssistantMetrics
from omnigent.server.assistant_project_reads import resolve_project, ticket_exists
from omnigent.server.assistant_settings import (
    DISMISSALS_KEY,
    MAX_DISMISSALS,
    MAX_FLAGS,
    MAX_SNOOZES,
    dismissals_of,
    flag_id,
    flags_of,
    snoozes_of,
)
from omnigent.server.auth import LEVEL_READ
from omnigent.server.needs_you import (
    NEEDS_YOU_LIMIT_MAX,
    FlaggedRef,
    NeedsYouPage,
    read_needs_you,
)
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.assistant_mail_store import AssistantMailStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes


def flagged_refs(settings: Mapping[str, Any]) -> list[FlaggedRef]:
    """The stored flags as Needs-you sources, oldest first."""
    return [
        FlaggedRef(
            id=str(record.get("id", "")),
            kind=str(record.get("kind", "")),
            ref_id=str(record.get("ref_id", "")),
            project_id=record.get("project_id")
            if isinstance(record.get("project_id"), str)
            else None,
            reason=str(record.get("reason", "")),
            flagged_at=int(record.get("flagged_at") or 0),
        )
        for record in flags_of(settings)
    ]


def _hide_set_aside(
    page: NeedsYouPage,
    snoozes: Mapping[str, Mapping[str, Any]],
    dismissals: Mapping[str, int],
    now: int,
    limit: int,
) -> NeedsYouPage:
    """The items neither snoozed at *now* nor dismissed, cut to *limit*, and the dismissed ones
    still asking. A snoozed item comes back once its time passes."""
    dismissed = [item for item in page.items if item.id in dismissals]
    visible = [
        item
        for item in page.items
        if item.id not in dismissals and int(snoozes.get(item.id, {}).get("until", 0)) <= now
    ]
    return NeedsYouPage(
        items=visible[:limit],
        has_more=page.has_more or len(visible) > limit,
        is_complete=page.is_complete,
        dismissed=dismissed[:limit],
    )


def owner_needs_you(
    user_id: str | None,
    *,
    owner: str,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    conversation_store: ConversationStore,
    factory: FactoryRuntime | None,
    profiles: AssistantProfileStore | None,
    limit: int,
    now: int,
    assistant_mail: AssistantMailStore | None = None,
    metrics: AssistantMetrics | None = None,
) -> NeedsYouPage:
    """The person's Needs you list: the sources, with their flags and mailbox items, minus
    what they snoozed or dismissed. *owner* is canonical and keys the settings and the mailbox.

    :param metrics: Sees the full list before snoozes and dismissals, so a hidden item isn't
        counted as cleared.
    """
    settings = profiles.get_settings(owner) if profiles is not None else {}
    page = read_needs_you(
        user_id,
        project_store=project_store,
        ticket_store=ticket_store,
        conversation_store=conversation_store,
        factory=factory,
        limit=NEEDS_YOU_LIMIT_MAX,
        assistant_mail=assistant_mail,
        assistant_owner=owner,
        flags=flagged_refs(settings),
    )
    if metrics is not None:
        metrics.observe_needs_you(owner, page, now)
    return _hide_set_aside(page, snoozes_of(settings), dismissals_of(settings), now, limit)


def snooze_item(
    profiles: AssistantProfileStore,
    owner: str,
    item_id: str,
    *,
    until: int,
    choice: str | None,
    now: int,
) -> dict[str, Any]:
    """Hide *item_id* from the person's Needs you until *until*. Expired snoozes are dropped."""

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        snoozes = {
            key: entry for key, entry in snoozes_of(settings).items() if entry["until"] > now
        }
        snoozes[item_id] = {"until": until, "choice": choice}
        if len(snoozes) > MAX_SNOOZES:
            raise OmnigentError(
                "Too many items are snoozed; let one come back first", code=ErrorCode.CONFLICT
            )
        return {**settings, "snoozes": snoozes}

    profiles.update_settings(owner, change)
    return {"id": item_id, "until": until, "choice": choice}


def dismiss_item(
    profiles: AssistantProfileStore, owner: str, item_id: str, *, now: int
) -> dict[str, Any]:
    """Hide *item_id* from the person's Needs you for good, keeping the newest dismissals.

    Nothing changes on the ticket or session the item points at; its ask stays open there.
    """

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        dismissals = {key: at for key, at in dismissals_of(settings).items() if key != item_id}
        dismissals[item_id] = now
        newest = sorted(dismissals.items(), key=lambda entry: entry[1])[-MAX_DISMISSALS:]
        return {**settings, DISMISSALS_KEY: dict(newest)}

    profiles.update_settings(owner, change)
    return {"id": item_id, "dismissed": True}


def undismiss_item(profiles: AssistantProfileStore, owner: str, item_id: str) -> dict[str, Any]:
    """Bring *item_id* back to the person's Needs you; a no-op when it isn't dismissed."""

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        dismissals = dismissals_of(settings)
        if item_id not in dismissals:
            return settings
        return {**settings, DISMISSALS_KEY: {k: v for k, v in dismissals.items() if k != item_id}}

    profiles.update_settings(owner, change)
    return {"id": item_id, "dismissed": False}


def add_flag(
    profiles: AssistantProfileStore,
    owner: str,
    *,
    kind: str,
    ref_id: str,
    project_id: str | None,
    reason: str,
    now: int,
) -> FlaggedRef:
    """Flag *ref_id* for the person's Needs you, or update the reason of its existing flag.

    The flag keeps its first time, so it doesn't jump to the back of the wait.
    """
    item_id = flag_id(kind, ref_id)

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        records = flags_of(settings)
        existing = next((record for record in records if record.get("id") == item_id), None)
        flagged_at = int(existing["flagged_at"]) if existing else now
        others = [record for record in records if record.get("id") != item_id]
        if len(others) >= MAX_FLAGS:
            raise OmnigentError(
                f"Otto already has {MAX_FLAGS} flags; unflag one first", code=ErrorCode.CONFLICT
            )
        record = {
            "id": item_id,
            "kind": kind,
            "ref_id": ref_id,
            "project_id": project_id,
            "reason": reason,
            "flagged_at": flagged_at,
        }
        return {**settings, "flags": [*others, record]}

    profiles.update_settings(owner, change)
    return FlaggedRef(
        id=item_id,
        kind=kind,
        ref_id=ref_id,
        project_id=project_id,
        reason=reason,
        flagged_at=now,
    )


def remove_flag(profiles: AssistantProfileStore, owner: str, item_id: str) -> None:
    """Remove the flag *item_id*.

    :raises OmnigentError: ``NOT_FOUND`` when the person has no such flag.
    """
    removed = False

    def change(settings: dict[str, Any]) -> dict[str, Any]:
        nonlocal removed
        records = flags_of(settings)
        kept = [record for record in records if record.get("id") != item_id]
        removed = len(kept) != len(records)
        return {**settings, "flags": kept} if removed else settings

    profiles.update_settings(owner, change)
    if not removed:
        raise OmnigentError("No flag with that ID", code=ErrorCode.NOT_FOUND)


def resolve_flag_target(
    kind: str,
    ref_id: str,
    project_ref: str | None,
    *,
    user_id: str | None,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    factory: FactoryRuntime | None,
) -> tuple[str | None, str]:
    """``(project_id, ref_id)`` a flag stores, once the person can read what it points at.

    A project is named by ID or name, and its stored ref is its ID. A ticket is checked in the
    project the ref names. A session must be readable by the person.

    :raises OmnigentError: ``NOT_FOUND`` when the person can't read the target.
    """
    if kind == "project":
        read = resolve_project(
            ref_id, user_id=user_id, project_store=project_store, factory=factory
        )
        return read.project.id, read.project.id
    if kind == "ticket":
        read = resolve_project(
            project_ref or "", user_id=user_id, project_store=project_store, factory=factory
        )
        ticket_exists(read, ref_id, ticket_store=ticket_store, factory=factory)
        return read.project.id, ref_id
    try:
        uuid_to_bytes(ref_id)
    except InvalidUuidError:
        raise OmnigentError(
            "No session you can read has that ID", code=ErrorCode.NOT_FOUND
        ) from None
    conversation = conversation_store.get_conversation(ref_id)
    readable = permission_store is None or permission_store.check_access(
        user_id, ref_id, LEVEL_READ
    )
    if conversation is None or not readable:
        raise OmnigentError("No session you can read has that ID", code=ErrorCode.NOT_FOUND)
    return conversation.project_id, ref_id
