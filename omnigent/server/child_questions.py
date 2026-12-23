"""Process-local handoffs of informational child questions to their parent.

The human card remains available throughout. Restarts, unknown peers and evicted
handoffs fall back to that card; there is no durable handoff or expiry timer.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any
from weakref import WeakSet

import httpx
from cachetools import LRUCache
from pydantic import ValidationError

from omnigent.db.db_models import current_workspace_id
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Agent, Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_plugins import harness_capabilities
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.inner.async_utils import track_background_task
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server._elicitation_registry import (
    _discard_pre_resolved_harness_elicitation,
    _harness_pre_resolved_elicitations,
)
from omnigent.server.feature_flags import child_questions_to_parent_stamp
from omnigent.server.schemas import ChildQuestionWake, ElicitationResult
from omnigent.stores import AgentStore, ConversationStore
from omnigent.tools._elicitation_schema import validate_content_against_schema

PARENT_QUESTION_WINDOW_S = 60.0
QUESTION_PAYLOAD_MAX_BYTES = 16000
QUESTION_JSON_NODE_LIMIT = 512
QUESTION_COUNT_LIMIT = 32
QUESTION_OPTION_LIMIT = 32
QUESTION_FAMILY_READ_TIMEOUT_S = 5.0
_logger = logging.getLogger(__name__)


@dataclass
class _Handoff:
    parent_id: str
    fingerprint: str
    generation: str
    deadline: float
    schema: dict[str, Any]
    ancestor_ids: tuple[str, ...]
    source: str
    state: str = "active"
    reason: str | None = None
    delivery_observed: bool = False


_handoffs: WorkspaceScopedCache[tuple[str, str], _Handoff] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)
_registration_tasks: WorkspaceScopedCache[tuple[str, str], set[asyncio.Task[None]]] = (
    WorkspaceScopedCache(dict)
)
_stopping_registration_loops: WeakSet[asyncio.AbstractEventLoop] = WeakSet()
_question_observations: _QuestionObservations | None = None


def start_child_question_registrations() -> None:
    """Allow a serving lifespan to own new registrations on its event loop."""
    _stopping_registration_loops.discard(asyncio.get_running_loop())
    global _question_observations
    _question_observations = _QuestionObservations(asyncio.get_running_loop())


async def cancel_child_question_tasks(tasks: Iterable[asyncio.Task[None]]) -> None:
    """Cancel and join registrations owned by a hook, relay or server teardown."""
    owned = tuple(tasks)
    for task in owned:
        if not task.done() and not task.cancelling():
            task.cancel()
    await asyncio.gather(*owned, return_exceptions=True)


def cancel_child_question_registrations(
    session_id: str | None = None, elicitation_id: str | None = None
) -> tuple[asyncio.Task[None], ...]:
    """Request cancellation without yielding ownership of the current question."""
    if session_id is None:
        _stopping_registration_loops.add(asyncio.get_running_loop())
    groups = (
        _registration_tasks.all_values()
        if session_id is None
        else [_registration_tasks.get((session_id, elicitation_id or ""), set())]
    )
    tasks = tuple({task for group in groups for task in group})
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    return tasks


async def stop_child_question_registrations(
    session_id: str | None = None, elicitation_id: str | None = None
) -> None:
    """Join a resolved question's deliveries, or every delivery at server shutdown."""
    await cancel_child_question_tasks(
        cancel_child_question_registrations(session_id, elicitation_id)
    )


def child_questions_enabled() -> bool:
    """Read the live gate without I/O, including when a tool revisits a handoff."""
    return child_questions_to_parent_stamp() is True


def require_child_question_wake(parent_id: str, wake: ChildQuestionWake) -> None:
    """Admit only the current, unexpired question while the live server gate is on."""
    handoff = _handoffs.get((wake.conversation_id, wake.elicitation_id))
    now = time.time()
    if (
        not child_questions_enabled()
        or wake.expires_at <= now
        or handoff is None
        or handoff.parent_id != parent_id
        or handoff.generation != wake.generation
        or handoff.state != "active"
        or handoff.deadline <= now
        or not _matches_question(wake.conversation_id, wake.elicitation_id, handoff)
    ):
        raise OmnigentError(
            "This child question no longer needs a parent wake.",
            code=ErrorCode.CONFLICT,
            fields={"question_wake_not_run": True},
        )


def child_questions_turn_flag() -> dict[str, bool]:
    """Keep legacy turn bodies while off; missing stamps disable runner tools."""
    return {"child_questions_to_parent": True} if child_questions_enabled() else {}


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
    if not isinstance(questions, list) or not 1 <= len(questions) <= QUESTION_COUNT_LIMIT:
        return None
    properties: dict[str, Any] = {}
    for question in questions:
        if not isinstance(question, dict) or question.get("isSecret") is True:
            return None
        options = question.get("options", [])
        if not isinstance(options, list) or len(options) > QUESTION_OPTION_LIMIT:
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


def _within_json_budget(value: object) -> bool:
    remaining_nodes = QUESTION_JSON_NODE_LIMIT
    remaining_chars = QUESTION_PAYLOAD_MAX_BYTES
    pending = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        remaining_nodes -= 1
        if remaining_nodes < 0 or depth > 16:
            return False
        if isinstance(current, str):
            if len(current) + 2 > remaining_chars:
                return False
            remaining_chars -= 2
            for character in current:
                codepoint = ord(character)
                if character in ('"', "\\", "\b", "\f", "\n", "\r", "\t"):
                    remaining_chars -= 2
                elif 32 <= codepoint < 127:
                    remaining_chars -= 1
                else:
                    remaining_chars -= 6 if codepoint <= 65535 else 12
                if remaining_chars < 0:
                    return False
        elif isinstance(current, dict):
            if len(current) * 2 + len(pending) > remaining_nodes:
                return False
            remaining_chars -= 2 + max(0, 2 * len(current) - 1)
            for key, item in current.items():
                if not isinstance(key, str):
                    return False
                pending.extend(((key, depth + 1), (item, depth + 1)))
        elif isinstance(current, list):
            if len(current) + len(pending) > remaining_nodes:
                return False
            remaining_chars -= 2 + max(0, len(current) - 1)
            pending.extend((item, depth + 1) for item in current)
        elif (
            (current is not None and not isinstance(current, (bool, int, float)))
            or (isinstance(current, int) and current.bit_length() > 64)
            or (isinstance(current, float) and not math.isfinite(current))
        ):
            return False
        else:
            remaining_chars -= 4 if current is None else len(str(current))
        if remaining_chars < 0:
            return False
    return True


def _bounded_json(params: dict[str, Any], *, exclude_assignment: bool = False) -> str | None:
    value = params
    if exclude_assignment:
        if len(params) > QUESTION_JSON_NODE_LIMIT:
            return None
        value = {
            key: item
            for key, item in params.items()
            if key not in ("assigned_parent", "parent_deadline", "parent_pass_up_reason")
        }
    if not _within_json_budget(value):
        return None
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
    )
    return canonical if len(canonical) <= QUESTION_PAYLOAD_MAX_BYTES else None


def _fingerprint(params: dict[str, Any]) -> str | None:
    payload = params.get("ask_user_question")
    questions = payload.get("questions") if isinstance(payload, dict) else None
    if isinstance(questions, list):
        if len(questions) > QUESTION_COUNT_LIMIT:
            return None
        for question in questions:
            options = question.get("options") if isinstance(question, dict) else None
            if isinstance(options, list) and len(options) > QUESTION_OPTION_LIMIT:
                return None
    return _bounded_json(params, exclude_assignment=True)


class _QuestionObservations:
    """Bounded pending snapshots, read and changed only on the serving loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.pending: LRUCache[tuple[int, str, str], tuple[int, bool, str | None]] = LRUCache(
            maxsize=4096
        )
        self.observed_keys: frozenset[tuple[int, str, str]] = frozenset()

    def observe(self, session_id: str, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type not in ("response.elicitation_request", "response.elicitation_resolved"):
            return
        elicitation_id = event.get("elicitation_id")
        if not isinstance(elicitation_id, str):
            return
        key = (current_workspace_id(), session_id, elicitation_id)
        # Workers read an immutable key snapshot; only existing journeys survive disable.
        if not child_questions_enabled() and key not in self.observed_keys:
            return
        params = event.get("params")
        pending = event_type == "response.elicitation_request"
        fingerprint = _fingerprint(params) if pending and isinstance(params, dict) else None
        update = (pending_elicitations.observer_revision(), pending, fingerprint)
        resolution = None if pending else event
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is self.loop:
            self._apply(key, update, resolution)
        else:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self._apply, key, update, resolution)

    def _apply(
        self,
        key: tuple[int, str, str],
        update: tuple[int, bool, str | None],
        resolution: dict[str, Any] | None,
    ) -> None:
        previous = self.pending.get(key)
        if previous is not None and previous[0] > update[0]:
            return
        self.pending[key] = update
        if previous is None:
            self.observed_keys = frozenset(self.pending)
        if resolution is not None:
            finish_child_question(key[1], resolution)

    def get(self, session_id: str, elicitation_id: str) -> tuple[int, bool, str | None] | None:
        if asyncio.get_running_loop() is not self.loop:
            return None
        return self.pending.get((current_workspace_id(), session_id, elicitation_id))


def child_question_observer() -> Callable[[str, dict[str, Any]], None]:
    """Use the same registry observer in serving lifespans and in-process transports."""
    global _question_observations
    loop = asyncio.get_running_loop()
    if _question_observations is None or _question_observations.loop is not loop:
        _question_observations = _QuestionObservations(loop)
    return _question_observations.observe


def pending_child_question(session_id: str, elicitation_id: str) -> dict[str, Any] | None:
    """Read a bounded question snapshot without the registry's worker-shared lock."""
    observed = (
        _question_observations.get(session_id, elicitation_id)
        if _question_observations is not None
        else None
    )
    if observed is None or not observed[1] or observed[2] is None:
        return None
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "method": "elicitation/create",
        "params": json.loads(observed[2]),
    }


def _matches_question(session_id: str, elicitation_id: str, handoff: _Handoff) -> bool:
    observed = (
        _question_observations.get(session_id, elicitation_id)
        if _question_observations is not None
        else None
    )
    return observed is not None and observed[1] and observed[2] == handoff.fingerprint


def question_publication_condition(
    session_id: str, elicitation_id: str
) -> Callable[[dict[str, Any] | None], bool]:
    """Capture the original fingerprint before yielding to a publication worker."""
    observed = (
        _question_observations.get(session_id, elicitation_id)
        if _question_observations is not None
        else None
    )
    expected = observed[2] if observed is not None and observed[1] else None

    def matches(current: dict[str, Any] | None) -> bool:
        params = current.get("params") if current is not None else None
        return (
            expected is not None and isinstance(params, dict) and _fingerprint(params) == expected
        )

    return matches


def _transition(handoff: _Handoff, action: str) -> str | None:
    """Serialize parent claims, human resolution and lazy fallback on the owning loop."""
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
    *,
    commit: bool = True,
) -> bool | str:
    """Accept the winning verdict; ``commit=False`` keeps a parent claim reserved."""
    handoff = _handoffs.get((session_id, elicitation_id))
    observed = (
        _question_observations.get(session_id, elicitation_id)
        if _question_observations is not None
        else None
    )
    if (
        handoff is not None
        and handoff.state in ("answered", "human")
        and observed is not None
        and not observed[1]
    ):
        return False
    accepted_delivery = (
        handoff is not None
        and handoff.state == "answering"
        and handoff.delivery_observed
        and observed is not None
        and not observed[1]
    )
    if (
        handoff is not None
        and not accepted_delivery
        and not _matches_question(session_id, elicitation_id, handoff)
    ):
        _handoffs.pop((session_id, elicitation_id), None)
        handoff = None
    if handoff is None:
        return claim is None
    try:
        ElicitationResult.model_validate(verdict)
    except ValidationError:
        return False
    if claim is not None:
        if handoff.generation != claim or handoff.state != "answering":
            return False
        if commit:
            handoff.state = "answered"
        return handoff.generation
    if handoff.state == "answering":
        raise OmnigentError(
            "The parent is sending an answer. Retry your answer when that attempt finishes.",
            code=ErrorCode.PARENT_ANSWER_IN_FLIGHT,
            fields={"retryable": True},
        )
    return handoff.generation if _transition(handoff, "human") is None else False


async def release_question_claim(session_id: str, elicitation_id: str, claim: str) -> None:
    """Release only the rejected parent's reservation, retaining the human card."""
    handoff = _handoffs.get((session_id, elicitation_id))
    if handoff is not None and handoff.generation == claim and handoff.state == "answering":
        handoff.state = "unavailable"
        entry = _harness_pre_resolved_elicitations.get(elicitation_id)
        if entry is not None and entry.question_claim == claim:
            _discard_pre_resolved_harness_elicitation(session_id, elicitation_id, entry)
        await _publish_assignment(session_id, elicitation_id, handoff)


def finish_child_question(
    session_id: str, event: dict[str, Any], *, claim_complete: str | None = None
) -> None:
    """Invalidate a handoff when a native answer or cancelled wait clears it."""
    if event.get("type") != "response.elicitation_resolved":
        return
    elicitation_id = event.get("elicitation_id")
    if not isinstance(elicitation_id, str) or not elicitation_id:
        return
    handoff = _handoffs.get((session_id, elicitation_id))
    if handoff is not None:
        if (
            handoff.state == "answering"
            and claim_complete is None
            and event.get("action") == "accept"
            and event.get("reason") is None
        ):
            handoff.delivery_observed = True
            return
        if handoff.state in ("answered", "human") and claim_complete != handoff.generation:
            return
        if claim_complete is not None and handoff.generation != claim_complete:
            return
        if event.get("reason") == "unanswered":
            handoff.state = "unanswered"
        else:
            _handoffs.pop((session_id, elicitation_id), None)


async def _publish_assignment(session_id: str, elicitation_id: str, handoff: _Handoff) -> None:
    if _handoffs.get((session_id, elicitation_id)) is not handoff:
        return
    if not _matches_question(session_id, elicitation_id, handoff):
        return
    assignment: dict[str, Any] = {}
    if handoff.state == "active":
        assignment.update(assigned_parent=handoff.parent_id, parent_deadline=handoff.deadline)
    elif handoff.state == "passed_up" and handoff.reason:
        assignment["parent_pass_up_reason"] = handoff.reason
    await to_thread_joined(
        _publish_assignment_on_worker,
        session_id,
        elicitation_id,
        handoff.fingerprint,
        handoff.ancestor_ids,
        assignment,
    )


def _publish_assignment_on_worker(
    session_id: str,
    elicitation_id: str,
    fingerprint: str,
    ancestor_ids: tuple[str, ...],
    assignment: dict[str, Any],
) -> None:
    from omnigent.server.routes._sessions.helpers import (
        _ancestor_elicitation_mirror_lock,
        _targeted_elicitation_event,
    )

    def matches(current: dict[str, Any] | None) -> bool:
        current_params = current.get("params") if current is not None else None
        return isinstance(current_params, dict) and _fingerprint(current_params) == fingerprint

    with _ancestor_elicitation_mirror_lock:
        found = pending_elicitations.lookup(
            elicitation_id, conversation_id=session_id, condition=matches
        )
        if found is None:
            return
        event = found[1]
        params = event["params"]
        for key in ("assigned_parent", "parent_deadline", "parent_pass_up_reason"):
            params.pop(key, None)
        params.update(assignment)
        accepted = False

        def current_question(current: dict[str, Any] | None) -> bool:
            nonlocal accepted
            accepted = matches(current)
            return accepted

        session_stream.publish(session_id, event, pending_condition=current_question)
        if accepted:
            for ancestor_id in ancestor_ids:
                session_stream.publish(
                    ancestor_id, _targeted_elicitation_event(event, target_session_id=session_id)
                )


async def disable_child_question(arguments: dict[str, Any]) -> dict[str, str]:
    """Release a disabled handoff without authorizing or resolving an answer."""
    child_id = arguments.get("conversation_id")
    elicitation_id = arguments.get("elicitation_id")
    if isinstance(child_id, str) and isinstance(elicitation_id, str):
        handoff = _handoffs.get((child_id, elicitation_id))
        if handoff is not None and handoff.state == "active":
            handoff.state = "disabled"
        if handoff is not None:
            await _publish_assignment(child_id, elicitation_id, handoff)
    return {"error": "disabled"}


def schedule_child_question(
    session_id: str,
    event: dict[str, Any],
    source: str | None,
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    ancestor_ids: list[str] | None = None,
    family: Mapping[str, Conversation] | None = None,
) -> asyncio.Task[None] | None:
    """Offer a published question without holding up the human card or relay."""
    if source is None or not child_questions_enabled():
        return None
    if asyncio.get_running_loop() in _stopping_registration_loops:
        return None
    elicitation_id = event.get("elicitation_id")
    if not isinstance(elicitation_id, str):
        return None
    task = asyncio.create_task(
        register_child_question(
            session_id,
            event,
            source,
            store,
            runner_router,
            ancestor_ids=ancestor_ids,
            family=family,
        ),
        name=f"child-question-{session_id}",
    )
    key = (session_id, elicitation_id)
    tasks = _registration_tasks.setdefault(key, set())
    tasks.add(task)

    def finished(completed: asyncio.Task[None]) -> None:
        tasks.discard(completed)
        if not tasks and _registration_tasks.get(key) is tasks:
            _registration_tasks.pop(key, None)

    task.add_done_callback(finished)
    track_background_task(
        task,
        logger=_logger,
        failure_message="Child question registration failed",
    )
    return task


async def register_child_question(
    session_id: str,
    event: dict[str, Any],
    source: str | None,
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    ancestor_ids: list[str] | None = None,
    family: Mapping[str, Conversation] | None = None,
) -> None:
    """Offer an original question once, gating all added work before any I/O."""
    if source is None or not child_questions_enabled():
        return
    params = event.get("params", {})
    if not isinstance(params, dict):
        return
    if not _within_json_budget(params):
        return
    schema = _question_schema(params, source)
    elicitation_id = event.get("elicitation_id")
    if schema is None or not isinstance(elicitation_id, str):
        return
    fingerprint = _fingerprint(params)
    if fingerprint is None:
        return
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
        await _publish_assignment(session_id, elicitation_id, repark)
        return
    questions = params["ask_user_question"]["questions"]
    from omnigent.server.routes._sessions.helpers import _resolve_harness
    from omnigent.server.routes._sessions.orchestration import _get_runner_client

    def read_family() -> Any:
        child = (
            family.get(session_id)
            if family is not None
            else store.get_conversation(session_id, label_keys=())
        )
        if child is None or child.parent_conversation_id is None:
            return None
        parent = (
            family.get(child.parent_conversation_id)
            if family is not None
            else store.get_conversation(child.parent_conversation_id, label_keys=())
        )
        if (
            parent is None
            or parent.agent_id is None
            or child.root_conversation_id != parent.root_conversation_id
        ):
            return None
        from omnigent.runtime import _globals

        agent_store: AgentStore | None = _globals._agent_store
        agents_by_id: dict[str, Agent] = {}
        agent_ids = {
            conversation.agent_id
            for conversation in (child, parent)
            if not conversation.harness_override and conversation.agent_id is not None
        }
        if agent_store is not None:
            for agent_id in agent_ids:
                agent = agent_store.get(agent_id)
                if agent is not None:
                    agents_by_id[agent_id] = agent
        capabilities = harness_capabilities()
        child_harness = _resolve_harness(child, agents_by_id=agents_by_id)
        parent_harness = _resolve_harness(parent, agents_by_id=agents_by_id)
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
        async with asyncio.timeout(QUESTION_FAMILY_READ_TIMEOUT_S):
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
    # Concurrent re-parks share the first registration's deadline and identity.
    handoff = _handoffs.get((session_id, elicitation_id))
    if (
        handoff is not None
        and handoff.fingerprint == fingerprint
        and handoff.state not in ("answered", "human", "terminal")
    ):
        return
    handoff = _Handoff(
        parent.id,
        fingerprint,
        secrets.token_hex(16),
        time.time() + PARENT_QUESTION_WINDOW_S,
        schema,
        tuple(ancestor_ids or (parent.id,)),
        source=source,
    )
    if not _matches_question(session_id, elicitation_id, handoff):
        return
    _handoffs[(session_id, elicitation_id)] = handoff
    await _publish_assignment(session_id, elicitation_id, handoff)
    if (
        _handoffs.get((session_id, elicitation_id)) is not handoff
        or handoff.state != "active"
        or not _matches_question(session_id, elicitation_id, handoff)
    ):
        return
    if _transition(handoff, "check") is not None:
        await _publish_assignment(session_id, elicitation_id, handoff)
        return
    payload = {
        "type": "child_question",
        **child_questions_turn_flag(),
        "conversation_id": session_id,
        "elicitation_id": elicitation_id,
        "generation": handoff.generation,
        "parent_deadline": handoff.deadline,
        "questions": questions,
    }
    delivered = False
    try:
        response = await client.post(f"/v1/sessions/{parent.id}/events", json=payload, timeout=5.0)
        response.raise_for_status()
        acknowledgement = response.json() if response.status_code == 200 else None
        delivered = (
            isinstance(acknowledgement, dict)
            and acknowledgement.get("child_question") == handoff.generation
            and acknowledgement.get("parent_answerable_questions") is True
        )
    except (httpx.HTTPError, ValueError):
        pass
    finally:
        if not delivered and handoff.state == "active":
            handoff.state = "unavailable"
        elif handoff.state == "active":
            _transition(handoff, "check")
        if handoff.state != "active":
            await _publish_assignment(session_id, elicitation_id, handoff)


async def answer_child_question(
    caller_id: str,
    arguments: dict[str, Any],
    store: ConversationStore,
    runner_router: RunnerRouter | None = None,
    *,
    family: tuple[Conversation, Conversation] | None = None,
    agents_by_id: Mapping[str, Agent] | None = None,
    agent_store: AgentStore | None = None,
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
    handoff = _handoffs.get((child_id, elicitation_id))
    if handoff is None:
        return {"error": "stale"}
    failure = _transition(handoff, "check")
    if failure is not None:
        await _publish_assignment(child_id, elicitation_id, handoff)
        return {"error": failure}
    child, caller = (
        family
        if family is not None
        else await asyncio.to_thread(
            lambda: (
                store.get_conversation(child_id, label_keys=()),
                store.get_conversation(caller_id, label_keys=()),
            )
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
    if not _matches_question(child_id, elicitation_id, handoff):
        return {"error": "stale"}
    if arguments.get("generation") != handoff.generation:
        return {"error": "stale"}
    content = arguments.get("content")
    if action == "answer" and (
        not isinstance(content, dict)
        or len(content) > QUESTION_COUNT_LIMIT
        or _bounded_json(content) is None
        or any(value == [] for value in content.values())
        or validate_content_against_schema(content, handoff.schema) is None
    ):
        return {"error": "invalid_content"}
    if action == "answer" and runner_router is not None and child.runner_id:
        from omnigent.host.frames import CAP_MCP_REGISTRY
        from omnigent.mcp_selection import MCP_SELECTION_PREFIX
        from omnigent.server.session_mcp_selection import MAX_SESSION_MCP_SERVICES

        if not runner_router.runner_has_capability(child.runner_id, CAP_MCP_REGISTRY):
            child_agent_id = child.agent_id

            def runtime_selection_labels() -> tuple[dict[str, str], Mapping[str, Agent] | None]:
                labels = store.get_labels_with_prefix(
                    child_id, MCP_SELECTION_PREFIX, limit=MAX_SESSION_MCP_SERVICES + 1
                )
                agents = agents_by_id
                if agents is None and agent_store is not None and child_agent_id:
                    agents = agent_store.get_many([child_agent_id])
                return labels, agents

            labels, agents_by_id = await asyncio.to_thread(runtime_selection_labels)
            if len(labels) > MAX_SESSION_MCP_SERVICES:
                if (
                    _handoffs.get((child_id, elicitation_id)) is handoff
                    and handoff.state == "active"
                ):
                    handoff.state = "unavailable"
                    await _publish_assignment(child_id, elicitation_id, handoff)
                return {"error": "delivery_failed"}
            child = replace(child, labels={**child.labels, **labels})
    if _handoffs.get((child_id, elicitation_id)) is not handoff or not _matches_question(
        child_id, elicitation_id, handoff
    ):
        return {"error": "stale"}
    failure = _transition(handoff, "answering" if action == "answer" else "passed_up")
    if failure is None and action == "pass_up":
        handoff.reason = reason
    if failure is not None or action == "pass_up":
        await _publish_assignment(child_id, elicitation_id, handoff)
        return {"error": failure} if failure else {"status": "passed_up"}
    try:
        from omnigent.server.routes._sessions.helpers import _forward_approval_to_runner
        from omnigent.server.routes._sessions.orchestration import _resolve_elicitation

        verdict = {"elicitation_id": elicitation_id, "action": "accept", "content": content}
        runner_forwarded = False
        # Runner-held questions need confirmed delivery before consuming their human card.
        if handoff.source == "claude-sdk":
            try:
                runner_forwarded = await _forward_approval_to_runner(
                    child_id, verdict, runner_router, conversation=child, agents_by_id=agents_by_id
                )
            except OmnigentError:
                runner_forwarded = False
            if not runner_forwarded:
                if _handoffs.get((child_id, elicitation_id)) is handoff:
                    handoff.state = "unavailable"
                    await _publish_assignment(child_id, elicitation_id, handoff)
                return {"error": "delivery_failed"}

        resolution = await _resolve_elicitation(
            child_id,
            verdict,
            runner_router,
            store,
            question_claim=handoff.generation,
            question_ancestor_ids=handoff.ancestor_ids,
            conversation=child,
            runner_forwarded=runner_forwarded,
            agents_by_id=agents_by_id,
        )
        if resolution == "stale":
            return {"error": "stale"}
        return {"status": "answered"}
    except BaseException as error:
        if _handoffs.get((child_id, elicitation_id)) is handoff and handoff.state in (
            "answering",
            "answered",
        ):
            handoff.state = "unavailable"
            with contextlib.suppress(BaseException):
                await _publish_assignment(child_id, elicitation_id, handoff)
        if isinstance(error, OmnigentError):
            return {"error": "delivery_failed"}
        raise
