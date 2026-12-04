"""Verify a capped session's saved Smart Routing prompt before replaying it."""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

from starlette.requests import Request

from omnigent.entities import Conversation
from omnigent.server.schemas import SessionEventInput
from omnigent.server.session_level_cap import has_level_cap, hosted_by_requesting_runner
from omnigent.session_level_cap import TURN_ROUTING_REPLAY_LABEL
from omnigent.stores import ConversationStore

REPLAY_HEADER = "X-Omnigent-Routing-Replay"


def save_prompt(store: ConversationStore, conv: Conversation, body: SessionEventInput) -> None:
    """Remember a prompt only after the ordinary input path authorizes it."""
    from omnigent.runner.turn_routing import already_routed

    previous = conv.labels.get(TURN_ROUTING_REPLAY_LABEL)
    if previous is not None:
        store.replace_label_if(conv.id, TURN_ROUTING_REPLAY_LABEL, expected=previous, value=None)
    content = body.data.get("content")
    if (
        already_routed(conv)
        or body.tools is not None
        or body.created_by is not None
        or body.workflow_run_id is not None
        or not set(body.data).issubset({"role", "content", "stable_id"})
        or body.data.get("role") != "user"
        or not isinstance(content, list)
        or len(content) != 1
        or not isinstance(content[0], dict)
        or set(content[0]) != {"type", "text"}
        or content[0].get("type") != "input_text"
        or not isinstance(content[0].get("text"), str)
    ):
        return
    record = json.dumps(
        {
            "id": secrets.token_hex(16),
            "session_id": conv.id,
            "digest": hashlib.sha256(content[0]["text"].encode()).hexdigest(),
            "routed": False,
        }
    )
    store.set_labels(conv.id, {TURN_ROUTING_REPLAY_LABEL: record})


def bind_replay(
    store: ConversationStore, conv: Conversation, prompt: str, model: str | None
) -> str | None:
    """Bind a model only to this session's previously authorized prompt."""
    raw = conv.labels.get(TURN_ROUTING_REPLAY_LABEL)
    if not raw:
        return None
    try:
        record: Any = json.loads(raw)
    except ValueError:
        return None
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("id"), str)
        or record.get("session_id") != conv.id
        or record.get("routed") is not False
        or record.get("digest") != hashlib.sha256(prompt.encode()).hexdigest()
    ):
        return None
    record.update(model=model, routed=True)
    if not store.replace_label_if(
        conv.id, TURN_ROUTING_REPLAY_LABEL, expected=raw, value=json.dumps(record)
    ):
        return None
    return record["id"]


def verified_replay(request: Request, conv: Conversation, body: SessionEventInput) -> str | None:
    """Return the stored grant only for its bound runner and exact capped prompt."""
    nonce = request.headers.get(REPLAY_HEADER)
    if (
        not nonce
        or not has_level_cap(conv.labels)
        or not hosted_by_requesting_runner(request, conv)
    ):
        return None
    raw = conv.labels.get(TURN_ROUTING_REPLAY_LABEL)
    if not raw:
        return None
    try:
        record: Any = json.loads(raw)
    except ValueError:
        return None
    if (
        not isinstance(record, dict)
        or record.get("routed") is not True
        or record.get("id") != nonce
        or record.get("session_id") != conv.id
    ):
        return None
    content = body.data.get("content")
    if (
        body.type != "message"
        or body.tools is not None
        or body.created_by is not None
        or body.workflow_run_id is not None
        or body.model_override != record.get("model")
        or set(body.data) != {"role", "content", "stable_id"}
        or body.data.get("role") != "user"
        or body.data.get("stable_id") != nonce
        or not isinstance(content, list)
        or len(content) != 1
        or not isinstance(content[0], dict)
        or set(content[0]) != {"type", "text"}
        or content[0].get("type") != "input_text"
        or not isinstance(content[0].get("text"), str)
    ):
        return None
    if hashlib.sha256(content[0]["text"].encode()).hexdigest() != record.get("digest"):
        return None
    return raw
