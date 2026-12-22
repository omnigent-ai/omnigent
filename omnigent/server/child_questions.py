"""Process-local handoffs of informational child questions to their parent.

The human card remains available throughout. Restarts, unknown peers and evicted
handoffs fall back to that card; there is no durable handoff or expiry timer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
from cachetools import LRUCache
from pydantic import ValidationError

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import OmnigentError
from omnigent.harness_plugins import harness_capabilities
from omnigent.inner.async_utils import track_background_task
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server.feature_flags import Feature, _serving_feature_enabled
from omnigent.server.schemas import ElicitationResult
from omnigent.stores import ConversationStore
from omnigent.tools._elicitation_schema import validate_content_against_schema

PARENT_QUESTION_WINDOW_S = 60.0
QUESTION_PAYLOAD_MAX_BYTES = 16000
_logger = logging.getLogger(__name__)


@dataclass
class _Handoff:
    parent_id: str
    fingerprint: str
    generation: str
    deadline: float
    schema: dict[str, Any]
    ancestor_ids: tuple[str, ...]
    state: str = "active"
    reason: str | None = None


_handoffs: WorkspaceScopedCache[tuple[str, str], _Handoff] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)
_lock = threading.RLock()


def child_questions_enabled() -> bool:
    """Read the live gate without I/O, including when a tool revisits a handoff."""
    return _serving_feature_enabled(Feature.CHILD_QUESTIONS_TO_PARENT)


def _question_schema(params: dict[str, Any], source: str | None) -> dict[str, Any] | None:
    """Classify only supported question ingress and build its answer schema."""
    if not isinstance(params, dict):
        return None
    if params.get("target_session_id") is not None or params.get("mode") != "form":
        return None
    if params.get("is_blocking") is False:
        return None
    meta = params.get("_meta")
    if isinstance(meta, dict) and meta.get("codex_approval_kind") is not None:
        return None
    if source == "codex-native":
        if (
            params.get("phase") != "codex_request_user_input"
            or params.get("codex_method") != "item/tool/requestUserInput"
        ):
            return None
    elif source in ("claude-sdk", "claude-native"):
        policy = "claude_sdk_permission" if source == "claude-sdk" else "claude_native_permission"
        if params.get("phase") != "pre_tool_use" or params.get("policy_name") != policy:
            return None
        if params.get("tool_name") != "AskUserQuestion":
            return None
    else:
        return None
    payload = params.get("ask_user_question")
    questions = payload.get("questions") if isinstance(payload, dict) else None
    if not isinstance(questions, list) or not questions:
        return None
    properties: dict[str, Any] = {}
    for question in questions:
        if not isinstance(question, dict) or question.get("isSecret") is True:
            return None
        key = question.get("id") if source == "codex-native" else question.get("question")
        if not isinstance(key, str) or not key or key in properties:
            return None
        value_schema: dict[str, Any] = {"type": "string", "minLength": 1, "maxLength": 16000}
        if (
            source == "codex-native"
            and question.get("isOther") is False
            and question.get("options")
        ):
            value_schema["enum"] = [option["label"] for option in question["options"]]
        if question.get("multiSelect") is True:
            value_schema = {"type": "array", "items": value_schema, "minItems": 1}
        properties[key] = value_schema
    return {"type": "object", "properties": properties, "required": list(properties)}


def _fingerprint(params: dict[str, Any]) -> str:
    return json.dumps(
        {
            key: value
            for key, value in params.items()
            if key not in ("assigned_parent", "parent_deadline", "parent_pass_up_reason")
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _transition(handoff: _Handoff, action: str) -> str | None:
    """Serialize parent claims, human resolution and lazy fallback under _lock."""
    if action == "human":
        if handoff.state in ("answered", "human", "answering", "terminal"):
            return "stale"
        handoff.state = "human"
        return None
    if handoff.state != "active":
        return "stale"
    if not child_questions_enabled():
        handoff.state = "disabled"
        return "disabled"
    if time.time() >= handoff.deadline:
        handoff.state = "expired"
        return "expired"
    if action != "check":
        handoff.state = action
    return None


def claim_question_resolution(
    session_id: str,
    elicitation_id: str,
    claim: str | None = None,
    verdict: dict[str, Any] | None = None,
) -> bool:
    """Let the shared resolver accept only the winning human or parent verdict."""
    with _lock:
        handoff = _handoffs.get((session_id, elicitation_id))
        if handoff is None:
            return claim is None
        try:
            ElicitationResult.model_validate(verdict)
        except ValidationError:
            return False
        if claim is not None:
            if handoff.generation != claim or handoff.state != "answering":
                return False
            handoff.state = "answered"
            return True
        return _transition(handoff, "human") is None


def finish_child_question(session_id: str, event: dict[str, Any]) -> None:
    """Invalidate a handoff when a native answer or cancelled wait clears it."""
    if event.get("type") != "response.elicitation_resolved":
        return
    elicitation_id = event.get("elicitation_id")
    if not isinstance(elicitation_id, str) or not elicitation_id:
        return
    with _lock:
        handoff = _handoffs.get((session_id, elicitation_id))
        if handoff is not None and handoff.state not in ("answered", "human"):
            handoff.state = "unanswered" if event.get("reason") == "unanswered" else "terminal"


def _publish_assignment(session_id: str, elicitation_id: str, handoff: _Handoff) -> None:
    from omnigent.server.routes._sessions.helpers import _targeted_elicitation_event

    with _lock:
        if _handoffs.get((session_id, elicitation_id)) is not handoff:
            return
        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None or _fingerprint(found[1]["params"]) != handoff.fingerprint:
            return
        event = found[1]
        params = event["params"]
        params.pop("assigned_parent", None)
        params.pop("parent_deadline", None)
        params.pop("parent_pass_up_reason", None)
        if handoff.state == "active":
            params.update(assigned_parent=handoff.parent_id, parent_deadline=handoff.deadline)
        elif handoff.state == "passed_up" and handoff.reason:
            params["parent_pass_up_reason"] = handoff.reason
        session_stream.publish(session_id, event)
        for ancestor_id in handoff.ancestor_ids:
            session_stream.publish(
                ancestor_id, _targeted_elicitation_event(event, target_session_id=session_id)
            )


def disable_child_question(arguments: dict[str, Any]) -> dict[str, str]:
    """Release a disabled handoff without authorizing or resolving an answer."""
    child_id = arguments.get("conversation_id")
    elicitation_id = arguments.get("elicitation_id")
    if isinstance(child_id, str) and isinstance(elicitation_id, str):
        with _lock:
            handoff = _handoffs.get((child_id, elicitation_id))
            if handoff is not None and handoff.state == "active":
                handoff.state = "disabled"
        if handoff is not None:
            _publish_assignment(child_id, elicitation_id, handoff)
    return {"error": "disabled"}


def schedule_child_question(
    session_id: str,
    event: dict[str, Any],
    source: str | None,
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    ancestor_ids: list[str] | None = None,
) -> None:
    """Offer a published question without holding up the human card or relay."""
    if source is None or not child_questions_enabled():
        return
    track_background_task(
        asyncio.create_task(
            register_child_question(
                session_id, event, source, store, runner_router, ancestor_ids=ancestor_ids
            ),
            name=f"child-question-{session_id}",
        ),
        logger=_logger,
        failure_message="Child question registration failed",
    )


async def register_child_question(
    session_id: str,
    event: dict[str, Any],
    source: str | None,
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    ancestor_ids: list[str] | None = None,
) -> None:
    """Offer an original question once, gating all added work before any I/O."""
    if source is None or not child_questions_enabled():
        return
    params = event.get("params", {})
    schema = _question_schema(params, source)
    elicitation_id = event.get("elicitation_id")
    if schema is None or not isinstance(elicitation_id, str):
        return
    fingerprint = _fingerprint(params)
    with _lock:
        previous = _handoffs.get((session_id, elicitation_id))
        repark = (
            previous
            if previous is not None
            and previous.fingerprint == fingerprint
            and previous.state not in ("answered", "human", "terminal")
            else None
        )
        if repark is not None:
            _transition(repark, "check")
    if repark is not None:
        _publish_assignment(session_id, elicitation_id, repark)
        return
    questions = params["ask_user_question"]["questions"]
    if len(json.dumps(questions).encode("utf-8")) > QUESTION_PAYLOAD_MAX_BYTES:
        return
    from omnigent.server.routes._sessions.helpers import _resolve_harness
    from omnigent.server.routes._sessions.orchestration import _get_runner_client

    def read_family() -> Any:
        child = store.get_conversation(session_id, label_keys=())
        if child is None or child.parent_conversation_id is None:
            return None
        parent = store.get_conversation(child.parent_conversation_id, label_keys=())
        if (
            parent is None
            or parent.agent_id is None
            or child.root_conversation_id != parent.root_conversation_id
        ):
            return None
        capabilities = harness_capabilities()
        child_harness = _resolve_harness(child)
        parent_harness = _resolve_harness(parent)
        if child_harness != source:
            return None
        for harness in (child_harness, parent_harness):
            if harness is None:
                return None
            capability = capabilities.get(harness)
            if capability is None or not capability.parent_answerable_questions:
                return None
        return parent

    try:
        parent = await asyncio.to_thread(read_family)
    except Exception:
        _logger.warning("Couldn't read child question family", exc_info=True)
        return
    if parent is None or not child_questions_enabled():
        return
    if runner_router is not None and (
        not parent.runner_id or not runner_router.runner_is_online(parent.runner_id)
    ):
        return
    try:
        client = await _get_runner_client(
            parent.id, runner_router, conversation=parent, for_control=True
        )
    except (OmnigentError, httpx.HTTPError):
        return
    if client is None or not child_questions_enabled():
        return
    with _lock:
        # Concurrent re-parks share the first registration's deadline and identity.
        handoff = _handoffs.get((session_id, elicitation_id))
        if (
            handoff is not None
            and handoff.fingerprint == fingerprint
            and handoff.state not in ("answered", "human", "terminal")
        ):
            return
        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None or _fingerprint(found[1]["params"]) != fingerprint:
            return
        handoff = _Handoff(
            parent.id,
            fingerprint,
            secrets.token_hex(16),
            time.time() + PARENT_QUESTION_WINDOW_S,
            schema,
            tuple(ancestor_ids or (parent.id,)),
        )
        _handoffs[(session_id, elicitation_id)] = handoff
    _publish_assignment(session_id, elicitation_id, handoff)
    payload = {
        "type": "child_question",
        "conversation_id": session_id,
        "elicitation_id": elicitation_id,
        "generation": handoff.generation,
        "parent_deadline": handoff.deadline,
        "questions": questions,
    }
    try:
        response = await client.post(f"/v1/sessions/{parent.id}/events", json=payload, timeout=5.0)
        response.raise_for_status()
        delivered = (
            response.status_code == 200
            and response.json().get("child_question") == handoff.generation
        )
    except (httpx.HTTPError, ValueError):
        delivered = False
    with _lock:
        if not delivered and handoff.state == "active":
            handoff.state = "unavailable"
        elif handoff.state == "active":
            _transition(handoff, "check")
    if handoff.state != "active":
        _publish_assignment(session_id, elicitation_id, handoff)


async def answer_child_question(
    caller_id: str,
    arguments: dict[str, Any],
    store: ConversationStore,
    runner_router: RunnerRouter | None = None,
) -> dict[str, Any]:
    """Authorize a direct parent's answer or pass-up, then use the shared resolver."""
    child_id = arguments.get("conversation_id")
    elicitation_id = arguments.get("elicitation_id")
    action = arguments.get("action")
    if (
        not isinstance(child_id, str)
        or not isinstance(elicitation_id, str)
        or action not in ("answer", "pass_up")
    ):
        return {"error": "invalid_arguments"}
    reason = arguments.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
        return {"error": "invalid_arguments"}
    with _lock:
        handoff = _handoffs.get((child_id, elicitation_id))
        if handoff is None:
            return {"error": "stale"}
        failure = _transition(handoff, "check")
    if failure is not None:
        _publish_assignment(child_id, elicitation_id, handoff)
        return {"error": failure}
    child, caller = await asyncio.to_thread(
        lambda: (
            store.get_conversation(child_id, label_keys=()),
            store.get_conversation(caller_id, label_keys=()),
        )
    )
    if (
        child is None
        or caller is None
        or child.parent_conversation_id != caller_id
        or child.root_conversation_id != caller.root_conversation_id
        or handoff.parent_id != caller_id
    ):
        return {"error": "not_direct_child"}
    found = pending_elicitations.lookup(elicitation_id, conversation_id=child_id)
    if found is None or found[1].get("params", {}).get("target_session_id") not in (
        None,
        child_id,
    ):
        return {"error": "stale"}
    if _fingerprint(found[1]["params"]) != handoff.fingerprint:
        return {"error": "stale"}
    if arguments.get("generation") != handoff.generation:
        return {"error": "stale"}
    content = arguments.get("content")
    if action == "answer" and (
        not isinstance(content, dict)
        or len(json.dumps(content).encode("utf-8")) > QUESTION_PAYLOAD_MAX_BYTES
        or any(value == [] for value in content.values())
        or validate_content_against_schema(content, handoff.schema) is None
    ):
        return {"error": "invalid_content"}
    with _lock:
        if _handoffs.get((child_id, elicitation_id)) is not handoff:
            return {"error": "stale"}
        failure = _transition(handoff, "answering" if action == "answer" else "passed_up")
        if failure is None and action == "pass_up":
            handoff.reason = reason
    if failure is not None or action == "pass_up":
        _publish_assignment(child_id, elicitation_id, handoff)
        return {"error": failure} if failure else {"status": "passed_up"}
    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation

    await _resolve_elicitation(
        child_id,
        {"elicitation_id": elicitation_id, "action": "accept", "content": content},
        runner_router,
        store,
        question_claim=handoff.generation,
    )
    return {"status": "answered"}
