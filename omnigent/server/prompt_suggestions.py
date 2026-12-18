"""Best-effort, owner-only next prompts using the isolated host inference."""

import asyncio
import json
from collections import OrderedDict

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import MessageData
from omnigent.runner.routing import RunnerRouter
from omnigent.stores import ConversationStore


def clean_prediction(raw: object) -> str | None:
    """Only plain, short drafts. In particular never offer a shell or slash command."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip('"').strip()
    if (
        not text
        or len(text) > 160
        or len(text.split()) > 20
        or not text.isprintable()
        or text.startswith(("!", "/", "`", "<", "{", "[", "@", "$"))
        or text.lower().rstrip(".") in {"none", "null", "n/a", "no suggestion"}
    ):
        return None
    return text


def _exchange(store: ConversationStore, session: str, reply_id: str) -> str | None:
    from omnigent.server.routes._sessions.helpers import _message_text

    # Scan only messages. No tool results, reasoning, hidden prompts or attachment payloads.
    reply = None
    for item in store.list_items(session, order="desc", type="message", limit=100).data:
        data = item.data
        if not isinstance(data, MessageData) or data.is_meta:
            continue
        if reply is None:
            if (
                item.id != reply_id
                or item.status != "completed"
                or data.role != "assistant"
                or data.interrupted
                or data.phase in {"commentary", "partial_answer"}
            ):
                return None
            reply = _message_text(data.content)
            if not reply:
                return None
        elif data.role == "user":
            user = _message_text(data.content)
            if not user or data.origin or data.subagent_return_id:
                return None
            return json.dumps(
                {"user": user[:1000], "assistant": reply[-3000:]}, ensure_ascii=False
            )
    return None


class PromptSuggestions:
    """Coalesce concurrent tabs and bound the per-worker cache including empty predictions."""

    def __init__(self, store: ConversationStore, runners: RunnerRouter | None) -> None:
        self.store = store
        self.runners = runners
        self.tasks: OrderedDict[tuple[int, str, str], asyncio.Task[str | None]] = OrderedDict()

    async def get(self, session: str, reply_id: str) -> str | None:
        from omnigent.server.background_session_titles import _session_is_running

        if self.runners is None or _session_is_running(session):
            return None
        exchange = await asyncio.to_thread(_exchange, self.store, session, reply_id)
        if not exchange:
            return None
        key = (current_workspace_id(), session, reply_id)
        task = self.tasks.get(key)
        if task is None:
            if len(self.tasks) >= 128:
                finished = next((k for k, t in self.tasks.items() if t.done()), None)
                if finished is None:
                    return None
                del self.tasks[finished]
            task = asyncio.create_task(self._predict(self.runners, key, exchange))
            self.tasks[key] = task
        result = await asyncio.shield(task)
        return None if _session_is_running(session) else result

    async def _predict(
        self, runners: RunnerRouter, key: tuple[int, str, str], exchange: str
    ) -> str | None:
        session = key[1]
        try:
            async with asyncio.timeout(14):
                routed = await asyncio.to_thread(runners.client_for_existing_conversation, session)
                if routed is None:
                    self.tasks.pop(key, None)
                    return None
                response = await routed.client.post(
                    f"/v1/sessions/{session}/background-title",
                    json={"prompt": exchange, "purpose": "prompt_suggestion"},
                    timeout=13,
                )
                response.raise_for_status()
                payload = response.json()
                if payload.get("status") == "generated":
                    return clean_prediction(payload.get("title"))
        except Exception:  # noqa: BLE001 - The runner can disappear at any time. Never log the exchange.
            pass
        # Only cache a model decision. A later visit can retry after a runner outage.
        self.tasks.pop(key, None)
        return None
