"""Show a prompt an agent's terminal is waiting on as a pending elicitation.

A native harness can stop on a dialog that only its terminal shows, such as a
hook asking for confirmation. Its runner reports the dialog with each status
edge as ``blocked_on``, but nothing put it in the session's pending
elicitations, so the chat, the Lead and the owner saw a running session. When a
reason holds for :data:`TERMINAL_PROMPT_GRACE_S` and the session has no other
pending elicitation, this publishes one marked ``terminal_prompt``, which the
web shows as "answer it in the terminal". It clears when the reason does.
"""

from __future__ import annotations

import asyncio
import contextvars
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from omnigent.db.db_models import current_workspace_id
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server.schemas import ElicitationRequestEvent, ElicitationRequestParams

# Long enough for the harness's own permission card to publish first.
TERMINAL_PROMPT_GRACE_S = 15.0
TERMINAL_PROMPT_POLICY = "terminal_prompt"
TERMINAL_PROMPT_MESSAGE = "The agent is waiting for an answer in its terminal"
# Reasons that aren't a prompt to show: a dialog the user opened, such as
# ``/model``, and the runner's guess from the screen that input may be needed.
_NOT_A_PROMPT = frozenset({"dialog open", "terminal prompt"})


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
        if reason in _NOT_A_PROMPT:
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
            prompt = _Prompt(
                reason=reason, elicitation_id=f"elicit_terminal_{secrets.token_hex(12)}"
            )
            # Off the event loop, a thread timer has no request context: run it in this one.
            context = contextvars.copy_context()
            prompt.timer = self.timer_factory(
                self.grace_s, lambda: context.run(self._publish, key, prompt)
            )
            self._prompts[key] = prompt

    def _publish(self, key: tuple[int, str], prompt: _Prompt) -> None:
        session_id = key[1]
        with self._lock:
            if self._prompts.get(key) is not prompt:
                return
            # A card from the harness itself already asks the same question.
            if pending_elicitations.count_for(session_id):
                return
            params = ElicitationRequestParams(
                mode="form",
                message=TERMINAL_PROMPT_MESSAGE,
                requestedSchema=None,
                url=None,
                phase="tool_call",
                policy_name=TERMINAL_PROMPT_POLICY,
                content_preview=prompt.reason,
                terminal_prompt=True,
            )
            event = ElicitationRequestEvent(
                type="response.elicitation_request",
                elicitation_id=prompt.elicitation_id,
                params=params,
            )
            session_stream.publish(session_id, event.model_dump())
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
            session_stream.publish(
                session_id,
                {"type": "response.elicitation_resolved", "elicitation_id": prompt.elicitation_id},
            )


terminal_prompts = TerminalPromptTracker()
