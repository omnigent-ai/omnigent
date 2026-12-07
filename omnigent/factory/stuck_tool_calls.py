"""Label silent tool calls and tell their project's router once, across restarts."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass

from omnigent.entities import ConversationItem
from omnigent.factory.background import background_scope
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, effective_router, retired_identities
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.planes.api import TurnDelivery, TurnDeliveryRequest
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    STUCK_LABEL_KEY,
    STUCK_NOTIFIED_LABEL_KEY,
    ConversationStore,
)

_logger = logging.getLogger(__name__)
STUCK_AFTER_S = 20 * 60
_CHECK_SECONDS = 60
_SUB_AGENT_TOOLS = frozenset(
    {"task", "agent", "subagenthandback", "spawn_agent", "wait_agent", "taskoutput", "send_input"}
)


@dataclass(frozen=True)
class OpenToolCall:
    """The command a session is waiting on."""

    name: str
    preview: str
    opened_at: float


def command_preview(arguments: object) -> str:
    """Return one short line naming the command or arguments."""
    parsed = arguments
    if isinstance(arguments, str):
        with contextlib.suppress(ValueError):
            parsed = json.loads(arguments)
    if isinstance(parsed, dict):
        value = parsed.get("command") or parsed.get("cmd") or next(iter(parsed.values()), "")
        parsed = " ".join(str(part) for part in value) if isinstance(value, list) else value
    text = re.sub(r"\s+", " ", str(parsed)).strip().replace("`", "'")
    return text if len(text) <= 120 else text[:119] + "…"


def open_tool_call(item: ConversationItem | None) -> OpenToolCall | None:
    """Read the latest call, excluding tools that wait on sub-agents."""
    if item is None or item.type != "function_call":
        return None
    data = item.data
    name = getattr(data, "name", None)
    if not name or re.split(r"[.:/]", name)[-1].lower() in _SUB_AGENT_TOOLS:
        return None
    return OpenToolCall(name, command_preview(getattr(data, "arguments", "")), item.created_at)


class StuckToolCallCheck:
    """Watch running Factory project sessions without changing their turns."""

    def __init__(
        self,
        factory: FactoryRuntime,
        conversations: ConversationStore,
        delivery: TurnDelivery,
        *,
        owner_scope: Callable[[str | None], AbstractContextManager[object]] = lambda _: (
            nullcontext()
        ),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._factory = factory
        self._conversations = conversations
        self._delivery = delivery
        self._owner_scope = owner_scope or (lambda _: nullcontext())
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        async def run() -> None:
            while True:
                await asyncio.sleep(_CHECK_SECONDS)
                try:
                    await self.check_once()
                except Exception:
                    _logger.exception("Stuck tool call check failed")

        self._task = asyncio.create_task(run(), name="stuck-tool-call-check")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def check_once(self) -> None:
        if not self._factory.background_enabled():
            return
        for labelled in (True, False):
            after = None
            while self._factory.background_enabled():
                page = await asyncio.to_thread(
                    self._conversations.list_tool_watch_candidates, labelled=labelled, after=after
                )
                for workspace_id, session_id in page:
                    try:
                        with background_scope(workspace_id):
                            await self._check_session(workspace_id, session_id)
                    except Exception:
                        _logger.warning("Could not check a silent tool call", exc_info=True)
                if not page:
                    break
                after = page[-1]

    async def _clear(self, session_id: str) -> None:
        for key in (STUCK_LABEL_KEY, STUCK_NOTIFIED_LABEL_KEY):
            await asyncio.to_thread(self._conversations.delete_label, session_id, key)

    async def _check_session(self, workspace_id: int, session_id: str) -> None:
        store = self._conversations
        conv = await asyncio.to_thread(store.get_conversation, session_id)
        if conv is None:
            return
        project = (
            await asyncio.to_thread(self._factory.project, conv.project_id, refresh_gate=False)
            if conv.project_id
            else None
        )
        if project is None:
            if STUCK_LABEL_KEY in conv.labels:
                await self._clear(session_id)
            return
        scope = await asyncio.to_thread(self._owner_scope, project.user_id)
        with scope:
            if not await asyncio.to_thread(self._factory.project_active, project):
                return
            activity = await asyncio.to_thread(store.get_session_activity, [session_id])
            running = activity.get(session_id)
            page = await asyncio.to_thread(store.list_items, session_id, limit=1, order="desc")
            item = page.data[0] if page.data else None
            call = open_tool_call(item)
            if (
                conv.archived
                or running is None
                or running.live_status != "running"
                or call is None
                or self._clock() - call.opened_at < STUCK_AFTER_S
            ):
                if STUCK_LABEL_KEY in conv.labels:
                    await self._clear(session_id)
                return
            assert item is not None
            receipt = hashlib.sha256(
                f"stuck-tool-v1:{workspace_id}:{session_id}:{item.id}".encode()
            ).hexdigest()[:32]
            if conv.labels.get(STUCK_NOTIFIED_LABEL_KEY) == receipt:
                return
            minutes = int((self._clock() - call.opened_at) // 60)
            reason = f"tool call: {call.name} `{call.preview}`, {minutes} min"[:256]
            await asyncio.to_thread(store.set_labels, session_id, {STUCK_LABEL_KEY: reason})
            settings = factory_settings(project.config)
            retired = retired_identities(settings)
            roles = await asyncio.to_thread(
                self._factory.identities.list_identities, project.id, limit=IDENTITY_PAGE_MAX
            )
            roles_by_id = {role.id: role for role in roles.items if role.id not in retired}
            router_role = roles_by_id.get(effective_router(settings, list(roles_by_id)) or "")
            router = (
                await asyncio.to_thread(
                    self._factory.project_session, project, router_role.active_session_id
                )
                if router_role is not None
                else None
            )
            if (
                router_role is None
                or router is None
                or router.id == session_id
                or router.labels.get(PROJECT_IDENTITY_LABEL_KEY) != router_role.id
            ):
                return
            text = (
                f"[Stuck tool call] Session `{session_id}` ({conv.title or 'Untitled'}) "
                f"has been on one tool call for {minutes} min with no output: "
                f"{call.name} `{call.preview}`. If it is stuck, stop its turn with "
                f'sys_session_interrupt(session_id="{session_id}"). It keeps its context; '
                "then message it about what to do instead."
            )
            accepted = await self._delivery.deliver(
                router.id,
                TurnDeliveryRequest(
                    workspace_id=workspace_id,
                    project_id=project.id,
                    user_id=project.user_id,
                    stable_id=receipt,
                    text=text,
                ),
            )
            if accepted is True:
                await asyncio.to_thread(
                    store.set_labels, session_id, {STUCK_NOTIFIED_LABEL_KEY: receipt}
                )
