"""Linking a Factory project to Slack channels.

Each link is a ``slack_binding`` document under the project, keyed by its own id, that
names one channel. Each channel is claimed once per workspace by a ``slack_channel``
document that's written and deleted in the same transaction as its link. Deleting the
project removes its links; the retention sweep then releases their claims, and until it
does another project can take the channel over, since its holder is gone. Each change
is then added to the project's ``slack_audit`` stream, which, like every beta event
stream, can lose an entry.

Only the project's owner can see, add or remove its links, or read their audit,
because messages in a linked channel reach agents that run with the owner's
credentials. This module only stores links: it posts nothing to Slack and relays
nothing from it.
"""

# No ``from __future__ import annotations``: FastAPI reads the dependency annotations.
import asyncio
import logging
import re
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import (
    DAY_RANGE_MAX,
    PAGE_MAX,
    BetaClaimTakenError,
    BetaStoreError,
    Event,
    Page,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.ticket_store import parse_id

_logger = logging.getLogger(__name__)

BINDING_KIND, CLAIM_KIND, AUDIT_STREAM = "slack_binding", "slack_channel", "slack_audit"
#: Keep lookup work independent of the link quota, so raising that quota cannot
#: make a lookup read more pages.
LINK_LOOKUP_LIMIT = 100
#: A Slack channel id: ``C…`` for a public channel, ``G…`` for an older private one.
CHANNEL_ID = re.compile(r"[CG][A-Z0-9]{2,30}")
#: A Slack workspace (team) id, ``T…``, or ``E…`` for an Enterprise Grid org.
TEAM_ID = re.compile(r"[TE][A-Z0-9]{2,30}")


class SlackLinkBody(BaseModel):
    """The Slack channel to link the project to."""

    model_config = ConfigDict(extra="forbid")

    channel_id: str = Field(max_length=32, description="The channel's id, e.g. C0123ABCD.")
    team_id: str | None = Field(
        default=None, max_length=32, description="The Slack workspace's id, e.g. T0123ABCD."
    )
    channel_name: str | None = Field(default=None, max_length=80)


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _cleaned(body: SlackLinkBody) -> tuple[str, str | None, str | None]:
    """The body's channel id, team id and channel name, as stored.

    :raises OmnigentError: ``INVALID_INPUT`` for an id that isn't a Slack id.
    """
    channel_id = body.channel_id.strip().upper()
    if not CHANNEL_ID.fullmatch(channel_id):
        raise _invalid("Give a Slack channel id like C0123ABCD")
    team_id = (body.team_id or "").strip().upper() or None
    if team_id is not None and not TEAM_ID.fullmatch(team_id):
        raise _invalid("A Slack workspace id looks like T0123ABCD; or leave it out")
    return channel_id, team_id, (body.channel_name or "").strip().lstrip("#") or None


def _link_json(binding_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "project.slack_link",
        "id": binding_id,
        "channel_id": payload.get("channel_id"),
        "team_id": payload.get("team_id"),
        "channel_name": payload.get("channel_name"),
        "linked_by": payload.get("linked_by"),
        "linked_at": payload.get("linked_at"),
    }


def list_links(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    *,
    after: str | None = None,
    limit: int = 50,
) -> Page[dict[str, Any]]:
    """One page of the project's links, in id order."""
    page = store.list_docs(project_id, BINDING_KIND, after=after, limit=limit)
    return Page(
        [_link_json(doc.key, doc.payload) for doc in page.items if doc.payload["v"] == 1],
        page.next_cursor,
    )


def _link_for(
    store: SqlAlchemyBetaFactoryStore, project_id: str, channel_id: str
) -> dict[str, Any] | None:
    """Find the project's link to *channel_id* within one fixed-size page."""
    page = list_links(store, project_id, limit=LINK_LOOKUP_LIMIT)
    if page.next_cursor is not None:
        raise OmnigentError(
            "This project has more Slack links than a channel lookup can read",
            code=ErrorCode.CONFLICT,
        )
    return next((found for found in page.items if found["channel_id"] == channel_id), None)


def record(store: SqlAlchemyBetaFactoryStore, project_id: str, action: str, **detail: Any) -> None:
    """Add a link change to the project's audit stream, after the change has committed.

    Like every beta event, it can be lost: a refused or failed append is logged, and
    the change it records still stands.
    """
    try:
        store.append_events(project_id, AUDIT_STREAM, [{"v": 1, "action": action, **detail}])
    except (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError) as error:
        _logger.warning(
            "Couldn't record a Slack link change in the audit stream (%s)", type(error).__name__
        )


def link(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    channel_id: str,
    *,
    team_id: str | None,
    channel_name: str | None,
    actor: str | None,
) -> dict[str, Any]:
    """Link the project to *channel_id*, claiming the channel; an existing link to it is
    returned as it is.

    :raises OmnigentError: ``CONFLICT`` when another project holds the channel, or
        ``NOT_FOUND`` when Factory turned off for the project meanwhile.
    """
    existing = _link_for(store, project_id, channel_id)
    if existing is not None:
        return existing
    binding_id = uuid.uuid4().hex
    payload = {
        "v": 1,
        "channel_id": channel_id,
        "team_id": team_id,
        "channel_name": channel_name,
        "linked_by": actor,
        "linked_at": int(time.time()),
    }
    try:
        claimed = store.put_with_claim(
            project_id, BINDING_KIND, binding_id, payload, claim_kind=CLAIM_KIND
        )
    except BetaClaimTakenError:
        # The holder may be a link to the same channel that this project made just now.
        existing = _link_for(store, project_id, channel_id)
        if existing is not None:
            return existing
        raise OmnigentError(
            "That Slack channel is linked to another project. A channel belongs to one "
            "project, so unlink it there first.",
            code=ErrorCode.CONFLICT,
        ) from None
    if claimed is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    record(
        store,
        project_id,
        "linked",
        actor=actor,
        binding_id=binding_id,
        channel_id=channel_id,
        took_over=claimed.took_over,
    )
    return _link_json(binding_id, payload)


def unlink(
    store: SqlAlchemyBetaFactoryStore, project_id: str, binding_id: str, *, actor: str | None
) -> bool:
    """Remove a link and free its channel; whether the project had it."""
    removed = store.delete_with_claim(project_id, BINDING_KIND, binding_id, claim_kind=CLAIM_KIND)
    if removed is None:
        return False
    channel_id = removed.get("channel_id")
    record(
        store, project_id, "unlinked", actor=actor, binding_id=binding_id, channel_id=channel_id
    )
    return True


def _audit_json(event: Event) -> dict[str, Any]:
    payload = event.payload
    return {
        "id": event.id,
        "action": payload.get("action"),
        "actor": payload.get("actor"),
        "binding_id": payload.get("binding_id"),
        "channel_id": payload.get("channel_id"),
        "took_over": payload.get("took_over") is True,
        "created_at": event.created_at,
    }


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """The owner's link routes, under ``/v1/projects/{project_id}/factory/slack``."""
    owner = Depends(gate.project(owner_only=True))
    base = "/v1/projects/{project_id}/factory/slack"

    def beta(request: Request) -> SqlAlchemyBetaFactoryStore:
        return request.app.state.factory.beta

    @router.get(base + "/links")
    async def get_slack_links(
        request: Request,
        caller: BetaCaller = owner,
        after: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """One page of the Slack channels the project is linked to, in link id order."""
        page = await asyncio.to_thread(
            list_links, beta(request), caller.project.id, after=after, limit=limit
        )
        return {"object": "list", "data": page.items, "next_cursor": page.next_cursor}

    @router.post(base + "/links")
    async def link_slack_channel(
        request: Request, body: SlackLinkBody, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Link the project to a Slack channel. A channel another project holds is refused
        with 409, unless that project is gone."""
        channel_id, team_id, channel_name = _cleaned(body)
        return await asyncio.to_thread(
            link,
            beta(request),
            caller.project.id,
            channel_id,
            team_id=team_id,
            channel_name=channel_name,
            actor=caller.user_id,
        )

    @router.delete(base + "/links/{binding_id}")
    async def unlink_slack_channel(
        request: Request, binding_id: str, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Remove a link, so any project can link its channel."""
        key = parse_id(binding_id)
        if key is None or not await asyncio.to_thread(
            unlink, beta(request), caller.project.id, key, actor=caller.user_id
        ):
            raise OmnigentError("This project has no such Slack link", code=ErrorCode.NOT_FOUND)
        return {"object": "project.slack_link", "id": key, "deleted": True}

    @router.get(base + "/audit")
    async def get_slack_link_audit(
        request: Request,
        caller: BetaCaller = owner,
        days: int = Query(30, ge=1, le=DAY_RANGE_MAX),
        after: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """The project's link changes over the last *days* days, oldest first."""
        today = day_of(time.time())
        page = await asyncio.to_thread(
            beta(request).read_events,
            caller.project.id,
            AUDIT_STREAM,
            first_day=today - days + 1,
            last_day=today,
            after=after,
            limit=limit,
        )
        events = [_audit_json(event) for event in page.items if event.payload["v"] == 1]
        return {"object": "list", "data": events, "next_cursor": page.next_cursor}
