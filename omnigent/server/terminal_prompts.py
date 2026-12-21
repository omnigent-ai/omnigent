"""Publish a dialog an agent's terminal waits on as a pending elicitation.

A runner reports such a dialog with each status edge as ``blocked_on``. Once a
reason holds for :data:`TERMINAL_PROMPT_GRACE_S` and no other elicitation of the
session's own is pending, a ``terminal_prompt`` elicitation is published, and a
sub-agent's is mirrored to its ancestors; it is answered in the terminal, so
verdicts for it are ignored. It is resolved when the reason changes or clears,
withdrawn when one of the session's own cards arrives after it, and re-checked
while one is pending.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from omnigent.db.db_models import current_workspace_id
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server import session_live_state
from omnigent.server.schemas import ElicitationRequestEvent, ElicitationRequestParams

# Long enough for the harness's own permission card to publish first.
TERMINAL_PROMPT_GRACE_S = 15.0
TERMINAL_PROMPT_POLICY = "terminal_prompt"
# Not a policy phase, so a runner attaching to the terminal opens no approval popup for it.
TERMINAL_PROMPT_PHASE = "terminal_prompt"
TERMINAL_PROMPT_MESSAGE = "The agent is waiting for an answer in its terminal"
TERMINAL_PROMPT_ID_PREFIX = "elicit_terminal_"
_ID_HEX_BYTES = 12
# The whole id, so a hook request id with the same prefix (32 hex digits) stays answerable.
_TERMINAL_PROMPT_ID = re.compile(rf"{TERMINAL_PROMPT_ID_PREFIX}[0-9a-f]{{{_ID_HEX_BYTES * 2}}}")
# Reasons that aren't a prompt to show: a dialog the user opened, such as
# ``/model``, and the runner's guess from the screen that input may be needed.
_NOT_A_PROMPT = frozenset({"dialog open", "terminal prompt"})
# An OpenCode provider retry reports its backoff the same way, with no dialog.
PROVIDER_RETRY_REASON = re.compile(r"Retrying(?: \(attempt \d+\))?(?::|$)")


def is_terminal_prompt_id(elicitation_id: str) -> bool:
    """Whether *elicitation_id* names a prompt answered in the terminal, not by a verdict."""
    return _TERMINAL_PROMPT_ID.fullmatch(elicitation_id) is not None


def _is_prompt(reason: str | None) -> bool:
    return bool(reason) and reason not in _NOT_A_PROMPT and not PROVIDER_RETRY_REASON.match(reason)


def _new_elicitation_id() -> str:
    return f"{TERMINAL_PROMPT_ID_PREFIX}{secrets.token_hex(_ID_HEX_BYTES)}"


def _is_own_card_request(event: dict[str, Any]) -> bool:
    """Whether *event* asks for a card of the session's own: not a terminal prompt or a mirror."""
    elicitation_id = event.get("elicitation_id")
    return (
        event.get("type") == "response.elicitation_request"
        and isinstance(elicitation_id, str)
        and not is_terminal_prompt_id(elicitation_id)
        and not (event.get("params") or {}).get("target_session_id")
    )


def _has_own_pending_card(session_id: str) -> bool:
    """Whether the session has a pending card of its own, not one mirrored from a sub-agent."""
    return pending_elicitations.count_for(session_id) > 0 and any(
        not (event.get("params") or {}).get("target_session_id")
        for event in pending_elicitations.snapshot_for(session_id)
    )


def _publish(session_id: str, event: dict[str, Any]) -> None:
    """Publish to the session, and mirror it to its ancestors' chats and Inbox."""
    session_stream.publish(session_id, event)
    store = session_live_state.conversation_store()
    if store is None:
        return
    from omnigent.server.routes._sessions.helpers import (
        _publish_elicitation_request_to_ancestors,
        _publish_elicitation_resolved_to_ancestors,
    )

    # The ordered worker keeps a prompt's mirror ahead of its clearing's mirror.
    if event["type"] == "response.elicitation_request":
        session_live_state.submit(
            "terminal_prompt_ancestors",
            _publish_elicitation_request_to_ancestors,
            store,
            session_id,
            event,
        )
    else:
        session_live_state.submit(
            "terminal_prompt_ancestors",
            _publish_elicitation_resolved_to_ancestors,
            store,
            session_id,
            event["elicitation_id"],
        )


class _Timer(Protocol):
    """A started timer: an event-loop handle, or a thread timer off the loop."""

    def cancel(self) -> None: ...


@dataclass
class _Prompt:
    reason: str
    elicitation_id: str
    timer: _Timer | None = None
    published: bool = False


def _start_timer(delay: float, action: Callable[[], None]) -> _Timer:
    """Run *action* after *delay* on the running event loop, else on a daemon thread."""
    try:
        return asyncio.get_running_loop().call_later(delay, action)
    except RuntimeError:
        timer = threading.Timer(delay, action)
        timer.daemon = True
        timer.start()
        return timer


@dataclass
class TerminalPromptTracker:
    """Per-session terminal prompts, published after a grace and cleared with the reason.

    Publishing and clearing both run under one lock, so a clear can't overtake
    the request it clears and leave the prompt pending.
    """

    grace_s: float = TERMINAL_PROMPT_GRACE_S
    timer_factory: Callable[[float, Callable[[], None]], _Timer] = _start_timer
    _prompts: dict[tuple[int, str], _Prompt] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def track(self, session_id: str, reason: str | None) -> None:
        """
        Record a session's status edge.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param reason: What the terminal is waiting on, e.g. ``"Bash command: ls"``,
            or ``None`` when the edge says it isn't waiting.
        """
        if not _is_prompt(reason):
            reason = None
        key = (current_workspace_id(), session_id)
        with self._lock:
            current = self._prompts.get(key)
            if current is not None and current.reason == reason:
                return
            if current is not None:
                del self._prompts[key]
                self._clear(session_id, current)
            if not reason:
                return
            prompt = _Prompt(reason=reason, elicitation_id=_new_elicitation_id())
            self._schedule(key, prompt)
            self._prompts[key] = prompt

    def observe(self, session_id: str, event: dict[str, Any]) -> None:
        """
        Withdraw a shown prompt when a card of the session's own arrives after it.

        The harness's card for the same dialog can outlast the grace; the prompt
        returns, under a new id, once no such card is pending.

        :param session_id: Session the event was published on, e.g. ``"conv_abc123"``.
        :param event: A published elicitation event.
        """
        # Checked before the lock: this runs again for the events published under it.
        if not _is_own_card_request(event):
            return
        key = (current_workspace_id(), session_id)
        with self._lock:
            prompt = self._prompts.get(key)
            if prompt is None or not prompt.published:
                return
            self._clear(session_id, prompt)
            prompt.published = False
            prompt.elicitation_id = _new_elicitation_id()
            self._schedule(key, prompt)

    def relinquish(self, session_id: str) -> None:
        """
        Drop a session's prompt once another replica owns it, so this one can't publish it.

        Only this replica forgets it: the new owner persists the session's count and mirrors.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        """
        from omnigent.server.routes._sessions.helpers import _ancestor_elicitation_mirror_lock

        key = (current_workspace_id(), session_id)
        with self._lock:
            current = self._prompts.pop(key, None)
            if current is None:
                return
            if current.timer is not None:
                current.timer.cancel()
            if current.published:
                # A mirror looks the prompt up and copies it to ancestors under this lock, so
                # it either lands before the eviction, which removes it, or finds nothing.
                # Lock order: the tracker's, then the mirror's; a mirror never takes the tracker's.
                with _ancestor_elicitation_mirror_lock:
                    pending_elicitations.evict(session_id, current.elicitation_id)

    def _schedule(self, key: tuple[int, str], prompt: _Prompt) -> None:
        # Off the event loop, a thread timer has no request context: run it in this one.
        context = contextvars.copy_context()
        prompt.timer = self.timer_factory(
            self.grace_s, lambda: context.run(self._publish, key, prompt)
        )

    def _publish(self, key: tuple[int, str], prompt: _Prompt) -> None:
        session_id = key[1]
        with self._lock:
            if self._prompts.get(key) is not prompt:
                return
            # Another card of the session's is pending, perhaps the harness's: look again later.
            if _has_own_pending_card(session_id):
                self._schedule(key, prompt)
                return
            params = ElicitationRequestParams(
                mode="form",
                message=TERMINAL_PROMPT_MESSAGE,
                requestedSchema=None,
                url=None,
                phase=TERMINAL_PROMPT_PHASE,
                policy_name=TERMINAL_PROMPT_POLICY,
                content_preview=prompt.reason,
                terminal_prompt=True,
            )
            event = ElicitationRequestEvent(
                type="response.elicitation_request",
                elicitation_id=prompt.elicitation_id,
                params=params,
            )
            _publish(session_id, event.model_dump())
            prompt.published = True

    def reset_for_tests(self) -> None:
        """Cancel every pending publish and forget every prompt."""
        with self._lock:
            prompts = list(self._prompts.values())
            self._prompts.clear()
        for prompt in prompts:
            if prompt.timer is not None:
                prompt.timer.cancel()

    @staticmethod
    def _clear(session_id: str, prompt: _Prompt) -> None:
        if prompt.timer is not None:
            prompt.timer.cancel()
        if prompt.published:
            _publish(
                session_id,
                {"type": "response.elicitation_resolved", "elicitation_id": prompt.elicitation_id},
            )


terminal_prompts = TerminalPromptTracker()
