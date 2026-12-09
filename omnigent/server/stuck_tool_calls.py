"""Tell a project's router when one of its sessions is stuck on a tool call, and label it.

A session can stay "running" for hours on one tool call that never returns, such as a
command reading a stdin that never closes: it posts no new items, so nothing else looks
wrong. Once a running project session's newest item has been an open tool call for
:data:`STUCK_AFTER_S`, with no newer item in that time, this check labels the session
:data:`STUCK_LABEL_KEY` and tells the project's router once, naming the command. What it
told the router is kept on the session as :data:`STUCK_ALERT_LABEL_KEY`, so a restart
doesn't report the same call again. When the session moves on or stops running, the
label clears and the alert is withdrawn if the router hasn't been given it yet, or else
followed by a note that it's resolved. The reliability loop reads the label for tickets
waiting on the session and leaves the router alert to this check.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from omnigent.stores.conversation_store import STUCK_ALERT_LABEL_KEY, STUCK_LABEL_KEY

_logger = logging.getLogger(__name__)

__all__ = [
    "RESOLVED_PREFIX",
    "STUCK_AFTER_S",
    "STUCK_ALERT_LABEL_KEY",
    "STUCK_LABEL_KEY",
    "StuckToolCallCheck",
    "start",
]
STUCK_AFTER_S = float(os.environ.get("OMNIGENT_STUCK_TOOL_CALL_MINUTES", "20")) * 60
NOTE_PREFIX = "Stuck tool call"
RESOLVED_PREFIX = "Stuck tool call resolved"
_CHECK_SECONDS = float(os.environ.get("OMNIGENT_STUCK_TOOL_CALL_CHECK_SECONDS", "60"))
# A call that hands work to a sub-agent stays open while it works in its own transcript.
_SUB_AGENT_TOOLS = frozenset({"Task", "Agent", "SubagentHandback"})
_PREVIEW_CHARS = 120


@dataclass
class _Watch:
    position: int
    since: float
    checked: bool = False


@dataclass(frozen=True)
class _Alert:
    """What the router was told about a stuck session's call."""

    position: int
    since: float
    router: str | None = None
    item_id: str | None = None

    def dump(self) -> str:
        return f"{self.position}:{int(self.since)}:{self.router or ''}:{self.item_id or ''}"

    @classmethod
    def parse(cls, value: str | None) -> _Alert | None:
        parts = (value or "").split(":")
        if len(parts) != 4 or not (parts[0].isdigit() and parts[1].isdigit()):
            return None
        position, since, router, item_id = parts
        return cls(int(position), float(since), router or None, item_id or None)


@dataclass(frozen=True)
class OpenToolCall:
    """The tool call a stuck session is waiting on."""

    name: str
    preview: str
    opened_at: float


def _state_path() -> Path:
    base = Path(os.environ.get("OMNIGENT_DATA_DIR") or "~/.omnigent").expanduser()
    return base / "reliability" / "stuck-sessions.json"


def command_preview(arguments: object) -> str:
    """One short line naming what a tool call runs, e.g. ``cat`` for ``{"command": "cat"}``."""
    parsed: object = arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError:
            parsed = arguments
    if isinstance(parsed, dict):
        value = parsed.get("command") or parsed.get("cmd") or next(iter(parsed.values()), "")
        parsed = " ".join(value) if isinstance(value, list) else value
    # Backticks would end the code span the preview is shown in.
    text = re.sub(r"\s+", " ", str(parsed)).strip().replace("`", "'")
    return text if len(text) <= _PREVIEW_CHARS else text[: _PREVIEW_CHARS - 1] + "…"


def open_tool_call(item: Any) -> OpenToolCall | None:
    """The tool call *item* opens, when it's one a session can be stuck on."""
    if item is None or getattr(item, "type", None) != "function_call":
        return None
    data = item.data
    name = getattr(data, "name", None) or (data.get("name") if isinstance(data, dict) else None)
    if not name or name in _SUB_AGENT_TOOLS:
        return None
    arguments = getattr(data, "arguments", None)
    if arguments is None and isinstance(data, dict):
        arguments = data.get("arguments")
    return OpenToolCall(
        name=str(name),
        preview=command_preview(arguments or ""),
        opened_at=float(item.created_at or 0),
    )


class StuckToolCallCheck:
    """Each minute, label and report project sessions stuck on one tool call."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._watches: dict[str, _Watch] = {}
        self._labelled: set[str] = self._load()
        self._task: asyncio.Task[None] | None = None

    @property
    def _notifications(self) -> Any:
        return getattr(self.app.state, "project_ticket_notifications", None)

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

    async def check_once(self, now: float | None = None) -> None:
        from omnigent.server.routes._sessions.common import _session_status_cache

        notifications = self._notifications
        if notifications is None:
            return
        now = time.time() if now is None else now
        conversations = notifications.inputs.conversations
        running = [sid for sid, status in _session_status_cache.items() if status == "running"]
        rows = await asyncio.to_thread(conversations.get_conversations, running) if running else {}
        live = {
            sid: conv
            for sid, conv in rows.items()
            if conv is not None and not conv.archived and conv.project_id
        }
        # A session that stopped running, or left its project, is no longer stuck.
        for sid in (set(self._watches) | self._labelled) - set(live):
            self._watches.pop(sid, None)
            if sid in self._labelled:
                await self._clear(conversations, sid, None, "stopped", now)
        for sid, conv in live.items():
            position = int(conv.next_position or 0)
            labels = conv.labels or {}
            watch = self._watches.get(sid)
            if watch is None or watch.position != position:
                alert = _Alert.parse(labels.get(STUCK_ALERT_LABEL_KEY))
                if watch is None and alert is not None and alert.position == position:
                    # Still on the call reported before a restart: don't report it again.
                    self._watches[sid] = _Watch(position=position, since=alert.since, checked=True)
                    continue
                self._watches[sid] = _Watch(position=position, since=now)
                if sid in self._labelled or STUCK_LABEL_KEY in labels or alert is not None:
                    await self._clear(conversations, sid, conv, "moved on", now)
                continue
            if watch.checked or now - watch.since < STUCK_AFTER_S:
                continue
            # One look at the newest item per quiet spell; it can only change with the position.
            watch.checked = True
            page = await asyncio.to_thread(conversations.list_items, sid, limit=1, order="desc")
            call = open_tool_call(page.data[0] if page.data else None)
            if call is None:
                continue
            minutes = int(max(now - call.opened_at, now - watch.since) // 60)
            reason = f"tool call: {call.name} `{call.preview}`, {minutes} min"
            await asyncio.to_thread(conversations.set_labels, sid, {STUCK_LABEL_KEY: reason})
            self._labelled.add(sid)
            self._save()
            alert = _Alert(position=position, since=watch.since)
            try:
                alert = await self._tell_router(conv, call, minutes, alert)
            finally:
                await asyncio.to_thread(
                    conversations.set_labels, sid, {STUCK_ALERT_LABEL_KEY: alert.dump()}
                )

    async def _clear(
        self, conversations: Any, session_id: str, conv: Any, outcome: str, now: float
    ) -> None:
        if conv is None:
            conv = await asyncio.to_thread(conversations.get_conversation, session_id)
        labels = (conv.labels or {}) if conv is not None else {}
        alert = _Alert.parse(labels.get(STUCK_ALERT_LABEL_KEY))
        try:
            for key in (STUCK_LABEL_KEY, STUCK_ALERT_LABEL_KEY):
                await asyncio.to_thread(conversations.delete_label, session_id, key)
        except Exception:
            _logger.warning("Could not clear %s on %s", STUCK_LABEL_KEY, session_id, exc_info=True)
            return
        if session_id in self._labelled:
            self._labelled.discard(session_id)
            self._save()
        if conv is not None and alert is not None and alert.router is not None:
            try:
                await self._resolve_alert(conv, alert.router, alert, outcome, now)
            except Exception:
                _logger.warning(
                    "Could not resolve the stuck alert for %s", session_id, exc_info=True
                )

    async def _resolve_alert(
        self, conv: Any, router_id: str, alert: _Alert, outcome: str, now: float
    ) -> None:
        """Take back an alert the router hasn't been given, or tell it the session recovered."""
        inputs = self._notifications.inputs
        if alert.item_id is not None and await inputs.withdraw(router_id, alert.item_id):
            return
        router = await asyncio.to_thread(inputs.conversations.get_conversation, router_id)
        project = await self._project(router.project_id) if router is not None else None
        if project is None:
            return
        minutes = int(max(0.0, now - alert.since) // 60)
        await self._send(
            router_id,
            f"[{RESOLVED_PREFIX}] Session `{conv.id[:8]}` ({(conv.title or '')[:80]}) {outcome} "
            f"after {minutes} min on that tool call, so the earlier alert about it no longer "
            "applies. Nothing to do.",
            project.user_id,
            label=RESOLVED_PREFIX,
        )

    async def _project(self, project_id: str | None) -> Any:
        if project_id is None:
            return None
        projects = self._notifications.projects
        owners = await asyncio.to_thread(projects.list_main_sessions)
        owner = next((user for pid, user, _main in owners if pid == project_id), None)
        return await asyncio.to_thread(projects.get, project_id, user_id=owner)

    async def _tell_router(
        self, conv: Any, call: OpenToolCall, minutes: int, alert: _Alert
    ) -> _Alert:
        """Tell the project's router, once; a stuck Lead can't act on its own alert."""
        from omnigent.server.project_router import router_session_id

        project = await self._project(conv.project_id)
        if project is None:
            return alert
        router = await router_session_id(self.app, project)
        if router is None or router == conv.id:
            return alert
        title = (conv.title or "")[:80]
        item = await self._send(
            router,
            f"[{NOTE_PREFIX}] Session `{conv.id[:8]}` ({title}) has been on one tool call for "
            f"{minutes} min with no output: {call.name} `{call.preview}`. It may be waiting on "
            "input that never comes. If it's stuck, stop its turn with "
            f'sys_session_interrupt(session_id="{conv.id}"): it keeps its context and its queued '
            "messages go in. Then message it about what to do instead.",
            project.user_id,
        )
        return replace(alert, router=router, item_id=getattr(item, "id", None))

    async def _send(
        self, session_id: str, text: str, user_id: str | None, *, label: str = NOTE_PREFIX
    ) -> Any:
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.system_turns import system_turn

        inputs = self._notifications.inputs
        item = await inputs.enqueue(
            session_id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": system_turn(text, label, own_headers=(label,)),
                        }
                    ],
                },
            ),
            user_id=user_id,
            headers=Headers(),
            first=False,
        )
        await inputs.deliver_pending(self.app, session_id)
        return item

    def _load(self) -> set[str]:
        """Sessions labelled before a restart, so their labels still clear."""
        try:
            stored = json.loads(_state_path().read_text())
        except (OSError, ValueError):
            return set()
        return {str(sid) for sid in stored} if isinstance(stored, list) else set()

    def _save(self) -> None:
        path = _state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(sorted(self._labelled)))
            os.replace(temporary, path)
        except OSError:
            _logger.warning("Could not save the stuck sessions list", exc_info=True)


def start(app: Any) -> StuckToolCallCheck:
    check = StuckToolCallCheck(app)
    app.state.stuck_tool_calls = check
    check.start()
    return check
