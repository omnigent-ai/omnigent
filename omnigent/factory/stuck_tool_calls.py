"""Label silent calls and notify the project's router (the Lead by default)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from bisect import bisect_right
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from omnigent.entities import ConversationItem
from omnigent.factory.background import background_scope
from omnigent.factory.identity_store import (
    IDENTITY_PAGE_MAX,
    effective_router,
    parse_id,
    retired_identities,
)
from omnigent.factory.instructions import WRAPPER_TAGS, defuse_tags, fenced_data
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.planes.api import TurnDelivery, TurnDeliveryRequest
from omnigent.process_logging import data_dir
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    STUCK_LABEL_KEY,
    STUCK_NOTIFIED_LABEL_KEY,
    ConversationStore,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

_logger = logging.getLogger(__name__)
STUCK_AFTER_S = 20 * 60
SESSIONS_PER_PASS = 32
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
    """Alert the project's router (the Lead by default) about silent tool calls."""

    def __init__(
        self,
        factory: FactoryRuntime,
        conversations: ConversationStore,
        delivery: TurnDelivery,
        *,
        running_sessions: Callable[[], list[tuple[int, str]]],
        state_path: Path | None = None,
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
        self._running_sessions = running_sessions
        self._state_path = state_path or data_dir() / "reliability" / "stuck-sessions.json"
        self._labelled: set[tuple[int, str]] = set()
        self._loaded = False
        self._cursor: tuple[int, str] | None = None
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
        if not self._loaded:
            self._labelled = await asyncio.to_thread(self._load)
            self._loaded = True
        running = set(self._running_sessions())
        candidates = sorted(running | self._labelled)
        offset = bisect_right(candidates, self._cursor) if self._cursor is not None else 0
        if offset >= len(candidates):
            offset = 0
        batch = candidates[offset : offset + SESSIONS_PER_PASS]
        remaining = len(candidates) - offset - len(batch)
        if remaining:
            _logger.warning("Stuck tool call check deferred %d sessions", remaining)
        for workspace_id, session_id in batch:
            if not self._factory.background_enabled():
                return
            try:
                with background_scope(workspace_id):
                    await self._check_session(
                        workspace_id,
                        session_id,
                        local_running=(workspace_id, session_id) in running,
                    )
            except Exception:
                _logger.warning("Could not check a silent tool call", exc_info=True)
            self._cursor = (workspace_id, session_id)
        if not remaining:
            self._cursor = None

    def _load(self) -> set[tuple[int, str]]:
        """Recover labelled IDs so a stopped session still clears after a restart."""
        try:
            stored = json.loads(self._state_path.read_text())
            return {
                (workspace, session_id)
                for workspace, session_id in stored
                if isinstance(workspace, int) and isinstance(session_id, str)
            }
        except (OSError, ValueError, TypeError):
            return set()

    def _save(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=self._state_path.parent, delete=False) as temporary:
            json.dump(sorted(self._labelled), temporary)
        os.replace(temporary.name, self._state_path)

    async def _remember(self, workspace_id: int, session_id: str) -> None:
        if (workspace_id, session_id) not in self._labelled:
            self._labelled.add((workspace_id, session_id))
            try:
                await asyncio.to_thread(self._save)
            except OSError:
                self._labelled.discard((workspace_id, session_id))
                raise

    async def _clear(self, workspace_id: int, session_id: str) -> None:
        for key in (STUCK_LABEL_KEY, STUCK_NOTIFIED_LABEL_KEY):
            await asyncio.to_thread(self._conversations.delete_label, session_id, key)
        await self._forget(workspace_id, session_id)

    async def _forget(self, workspace_id: int, session_id: str) -> None:
        if (workspace_id, session_id) in self._labelled:
            self._labelled.discard((workspace_id, session_id))
            await asyncio.to_thread(self._save)

    @staticmethod
    def _receipt(workspace_id: int, session_id: str, item_id: str) -> str:
        return hashlib.sha256(
            f"stuck-tool-v1:{workspace_id}:{session_id}:{item_id}".encode()
        ).hexdigest()[:32]

    async def _check_session(
        self, workspace_id: int, session_id: str, *, local_running: bool
    ) -> None:
        store = self._conversations
        conv = await asyncio.to_thread(
            store.get_conversation,
            session_id,
            label_keys=(STUCK_LABEL_KEY, STUCK_NOTIFIED_LABEL_KEY),
        )
        if conv is None:
            await self._clear(workspace_id, session_id)
            return
        if not local_running:
            page = await asyncio.to_thread(store.list_items, session_id, limit=1, order="desc")
            item = page.data[0] if page.data else None
            receipt = conv.labels.get(STUCK_NOTIFIED_LABEL_KEY)
            progressed = open_tool_call(item) is None or (
                item is not None
                and receipt is not None
                and receipt.split(":", 1)[0] != self._receipt(workspace_id, session_id, item.id)
            )
            # A handoff removes local ownership while the persisted turn keeps running.
            if (
                conv.archived
                or conv.project_id is None
                or conv.live_status in {"idle", "failed"}
                or progressed
            ):
                await self._clear(workspace_id, session_id)
            else:
                await self._forget(workspace_id, session_id)
            return
        project = (
            await asyncio.to_thread(self._factory.project, conv.project_id, refresh_gate=False)
            if conv.project_id
            else None
        )
        if project is None:
            if STUCK_LABEL_KEY in conv.labels or (workspace_id, session_id) in self._labelled:
                await self._clear(workspace_id, session_id)
            return
        scope = await asyncio.to_thread(self._owner_scope, project.user_id)
        with scope:
            if not await asyncio.to_thread(self._factory.project_active, project):
                return
            page = await asyncio.to_thread(store.list_items, session_id, limit=1, order="desc")
            item = page.data[0] if page.data else None
            call = open_tool_call(item)
            if conv.archived or call is None or self._clock() - call.opened_at < STUCK_AFTER_S:
                if STUCK_LABEL_KEY in conv.labels or (workspace_id, session_id) in self._labelled:
                    await self._clear(workspace_id, session_id)
                return
            assert item is not None
            receipt = self._receipt(workspace_id, session_id, item.id)
            notified = conv.labels.get(STUCK_NOTIFIED_LABEL_KEY)
            if notified == receipt:
                await self._remember(workspace_id, session_id)
                return
            minutes = int((self._clock() - call.opened_at) // 60)
            reason = f"tool call: {call.name} `{call.preview}`, {minutes} min"[:256]
            await self._remember(workspace_id, session_id)
            await asyncio.to_thread(store.set_labels, session_id, {STUCK_LABEL_KEY: reason})
            settings = factory_settings(project.config)
            retired = retired_identities(settings)
            roles = await asyncio.to_thread(
                self._factory.identities.list_identities, project.id, limit=IDENTITY_PAGE_MAX
            )
            roles_by_id = {role.id: role for role in roles.items if role.id not in retired}
            pinned = notified.split(":", 1) if notified else []
            destination = pinned[1] if len(pinned) == 2 and pinned[0] == receipt else None
            router_role = (
                next(
                    (
                        role
                        for role in roles_by_id.values()
                        if role.active_session_id == destination
                    ),
                    None,
                )
                if destination is not None
                else roles_by_id.get(effective_router(settings, list(roles_by_id)) or "")
            )
            router_session_id = (
                destination or router_role.active_session_id if router_role is not None else None
            )
            router = (
                await asyncio.to_thread(
                    store.get_conversation,
                    router_session_id,
                    label_keys=(PROJECT_IDENTITY_LABEL_KEY, CLOSED_LABEL_KEY),
                )
                if router_session_id is not None
                else None
            )
            if (
                router_role is None
                or router is None
                or router.archived
                or is_session_closed(router.labels, router.title)
                or parse_id(router.project_id) != parse_id(project.id)
                or self._factory.owner_of_session(router) != project.user_id
                or router.id == session_id
                or router.labels.get(PROJECT_IDENTITY_LABEL_KEY) != router_role.id
            ):
                return
            decision = f"{receipt}:{router.id}"
            if destination is None and not await asyncio.to_thread(
                store.replace_label_if,
                session_id,
                STUCK_NOTIFIED_LABEL_KEY,
                expected=notified,
                value=decision,
            ):
                return
            title = defuse_tags(conv.title or "Untitled", WRAPPER_TAGS)
            details = fenced_data(
                "STUCK_TOOL_CALL",
                "Session title and tool call",
                f"Title: {title}\nTool call: {call.name} `{call.preview}`",
            )
            text = (
                "[Stuck tool call] For the project's router (the Lead by default): "
                f"session `{session_id}` has been on one tool call for "
                f"{minutes} min with no output:\n\n{details}\n\n"
                "If it is stuck, ask the session's owner to open its page and press Stop. "
                "It keeps its context; then message it about what to do instead."
            )
            accepted = await self._delivery.deliver(
                router.id,
                TurnDeliveryRequest(
                    workspace_id=workspace_id,
                    project_id=project.id,
                    user_id=project.user_id,
                    stable_id=receipt,
                    text=text,
                    automatic="stuck_tool_call",
                    label_keys=(PROJECT_IDENTITY_LABEL_KEY, CLOSED_LABEL_KEY),
                ),
            )
            if accepted is True:
                await asyncio.to_thread(
                    store.replace_label_if,
                    session_id,
                    STUCK_NOTIFIED_LABEL_KEY,
                    expected=decision,
                    value=receipt,
                )
