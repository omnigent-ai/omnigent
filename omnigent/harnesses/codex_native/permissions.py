"""Mirror Codex's startup hook-review prompt into the web approval flow."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from omnigent.native.elicitation_reattach import HELD_POLL_READ_TIMEOUT_S
from omnigent.util.http_retry import retry_wait_seconds, wait_out_rate_limits

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)

_POLL_INTERVAL_S = 0.75
_STARTUP_OBSERVATION_WINDOW_S = 60.0
_SELECTION_POLL_S = 0.05
_SELECTION_POLLS = 10
_HOOK_COUNT_RE = re.compile(r"(?im)^\s*(\d+)\s+(?:hook is|hooks are)\s+new\s+or\s+changed\.")
_OPTION_RE = re.compile(r"(?m)^\s*(?:(?:›|>|❯)\s*)?(\d+)\.\s*(.*?)\s*$")
_SELECTED_OPTION_RE = re.compile(r"(?m)^\s*[›>❯]\s*(\d+)\.")


class _HookReviewGone(Exception):
    pass


@dataclass(frozen=True)
class CodexHookReviewPrompt:
    """The visible Codex hook-review choices."""

    hook_count: int | None
    selected_option: int | None
    trust_option: int | None
    continue_option: int | None

    def same_review(self, other: CodexHookReviewPrompt | None) -> bool:
        """Moving the cursor doesn't start a new review."""
        return (
            other is not None
            and self.hook_count == other.hook_count
            and self.trust_option == other.trust_option
            and self.continue_option == other.continue_option
        )

    @property
    def message(self) -> str:
        if self.hook_count is None:
            count = "new or changed hooks"
        elif self.hook_count == 1:
            count = "1 new or changed hook"
        else:
            count = f"{self.hook_count} new or changed hooks"
        return (
            f"Codex needs a decision about {count}. Review the hook definitions in the terminal "
            "before deciding. Approve trusts the listed hooks; reject continues without "
            "trusting them."
        )


def parse_codex_hook_review_prompt(screen: str) -> CodexHookReviewPrompt | None:
    """Parse the bounded Codex startup trust screen, not arbitrary terminal output."""
    if not re.search(r"(?im)^\s*Hooks need review\s*$", screen):
        return None

    options = {
        int(match.group(1)): match.group(2).casefold() for match in _OPTION_RE.finditer(screen)
    }
    trust_option = next(
        (index for index, label in options.items() if label.startswith("trust all and continue")),
        None,
    )
    continue_option = next(
        (
            index
            for index, label in options.items()
            if label.startswith("continue without trusting")
        ),
        None,
    )
    if trust_option is None or continue_option is None:
        return None

    count_match = _HOOK_COUNT_RE.search(screen)
    selected_match = _SELECTED_OPTION_RE.search(screen)
    return CodexHookReviewPrompt(
        hook_count=int(count_match.group(1)) if count_match else None,
        selected_option=int(selected_match.group(1)) if selected_match else None,
        trust_option=trust_option,
        continue_option=continue_option,
    )


def codex_hook_review_elicitation_id(session_id: str) -> str:
    """Return a unique id so a later review in the same session is a new request."""
    return f"elicit_codex_hooks_{session_id}_{secrets.token_hex(8)}"


async def _read_screen(instance: TerminalInstance) -> str | None:
    try:
        result = await instance.read(join_wrapped=True)
    except Exception:
        _logger.debug("codex hook-review screen read failed", exc_info=True)
        return None
    screen = result.get("screen") if isinstance(result, dict) else None
    return screen if isinstance(screen, str) else None


def _keys_for_action(prompt: CodexHookReviewPrompt, action: str) -> tuple[str, ...] | None:
    if prompt.selected_option is None:
        return None
    target = prompt.trust_option if action == "accept" else prompt.continue_option
    if target is None:
        return None
    movement = target - prompt.selected_option
    direction = "Down" if movement > 0 else "Up"
    return (direction,) * abs(movement) + ("Enter",)


async def _post_external_elicitation_resolved(
    client: httpx.AsyncClient, session_id: str, elicitation_id: str
) -> None:
    """Clear the chat card when the user resolves Codex's prompt in the terminal."""
    try:
        response = await wait_out_rate_limits(
            lambda: client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "external_elicitation_resolved",
                    "data": {"elicitation_id": elicitation_id},
                },
                timeout=10.0,
            )
        )
        if response.status_code >= 400:
            _logger.warning(
                "codex hook-review resolution rejected: status=%s body=%s",
                response.status_code,
                response.text[:512],
            )
    except httpx.HTTPError:
        _logger.exception("codex hook-review resolution POST failed")


async def _wait_for_hook_review_action(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    terminal: TerminalInstance,
    prompt: CodexHookReviewPrompt,
    elicitation_id: str,
) -> str | None:
    """Reconnect a severed wait with the same ID so it can collect a verdict made in the gap."""
    attempts = 0

    async def send_request() -> httpx.Response:
        nonlocal attempts
        if attempts:
            while (screen := await _read_screen(terminal)) is None:
                await asyncio.sleep(_POLL_INTERVAL_S)
            if not prompt.same_review(parse_codex_hook_review_prompt(screen)):
                raise _HookReviewGone
        attempts += 1
        return await client.post(
            f"/v1/sessions/{session_id}/hooks/native-permission-request",
            json={
                "elicitation_id": elicitation_id,
                "agent": "Codex",
                "policy_name": "codex_native_hook_review",
                "operation_type": "hook trust",
                "message": prompt.message,
                "content_preview": (
                    "Trust all and continue, or continue without trusting the hooks."
                ),
            },
            timeout=httpx.Timeout(HELD_POLL_READ_TIMEOUT_S, connect=10.0),
        )

    backoff = 1.0
    while True:
        try:
            response = await wait_out_rate_limits(send_request)
        except _HookReviewGone:
            return None
        except httpx.HTTPError:
            _logger.warning("codex hook-review wait interrupted; session=%s", session_id)
            response = None
        if response is not None and response.status_code < 500 and response.status_code != 429:
            if response.status_code >= 400:
                _logger.warning(
                    "codex hook-review request rejected: status=%s", response.status_code
                )
                return None
            if response.content:
                break
            screen = await _read_screen(terminal)
            if screen is not None and not prompt.same_review(
                parse_codex_hook_review_prompt(screen)
            ):
                return None
        # An empty 200 can also mean the long poll disconnected. Recheck the
        # terminal before retrying within the server's 30s reconnect grace.
        await asyncio.sleep(retry_wait_seconds(response, backoff=backoff))
        backoff = min(backoff * 2, 10.0)

    try:
        result = response.json()
    except ValueError:
        _logger.warning("codex hook-review request returned non-JSON")
        return None

    action = result.get("action") if isinstance(result, dict) else None
    return action if action in ("accept", "decline", "cancel") else None


async def _request_hook_review(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    terminal: TerminalInstance,
    prompt: CodexHookReviewPrompt,
    elicitation_id: str,
) -> bool:
    """Park the prompt in chat and return the selected choice to the TUI."""
    action = await _wait_for_hook_review_action(
        client,
        session_id=session_id,
        terminal=terminal,
        prompt=prompt,
        elicitation_id=elicitation_id,
    )
    if action is None:
        return False

    current_prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
    if current_prompt is None or not prompt.same_review(current_prompt):
        return False
    keys = _keys_for_action(current_prompt, action)
    if keys is None:
        _logger.warning(
            "codex hook-review choice could not be selected from the captured screen; session=%s",
            session_id,
        )
        return False

    for key in keys[:-1]:
        sent = await terminal.send(keys=key)
        if "error" in sent:
            _logger.warning(
                "failed to send codex hook-review key %r; session=%s",
                key,
                session_id,
            )
            return False
        await asyncio.sleep(_SELECTION_POLL_S)

    expected_option = (
        current_prompt.trust_option if action == "accept" else current_prompt.continue_option
    )
    # Codex can still be drawing the old selection when tmux returns.
    for attempt in range(_SELECTION_POLLS):
        confirmed_prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
        if confirmed_prompt is None or not prompt.same_review(confirmed_prompt):
            return False
        if confirmed_prompt.selected_option == expected_option:
            break
        if attempt == _SELECTION_POLLS // 2 and confirmed_prompt.selected_option is not None:
            # Startup can swallow an arrow. A numbered shortcut selects the
            # same row even if a late arrow has already moved the cursor.
            if "error" in await terminal.send(keys=str(expected_option)):
                return False
        await asyncio.sleep(_SELECTION_POLL_S)
    else:
        _logger.warning("codex hook-review selection was not confirmed; session=%s", session_id)
        return False

    sent = await terminal.send(keys="Enter")
    if "error" in sent:
        _logger.warning("failed to submit codex hook-review choice; session=%s", session_id)
        return False
    return True


async def supervise_codex_hook_review_mirror(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    terminal: TerminalInstance,
    poll_interval_s: float = _POLL_INTERVAL_S,
) -> None:
    """Mirror a live hook-review prompt and retain the terminal as the source of truth."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _STARTUP_OBSERVATION_WINDOW_S
    while True:
        prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
        if prompt is None:
            if loop.time() >= deadline:
                return
            await asyncio.sleep(poll_interval_s)
            continue

        # Only the terminal can end a review. A finished request (including a
        # failed key submission) must not mint a second card for this menu.
        elicitation_id = codex_hook_review_elicitation_id(session_id)
        async with asyncio.TaskGroup() as tasks:
            request_task = tasks.create_task(
                _request_hook_review(
                    client,
                    session_id=session_id,
                    terminal=terminal,
                    prompt=prompt,
                    elicitation_id=elicitation_id,
                )
            )
            try:
                while True:
                    await asyncio.sleep(poll_interval_s)
                    screen = await _read_screen(terminal)
                    if screen is not None and not prompt.same_review(
                        parse_codex_hook_review_prompt(screen)
                    ):
                        break
            except asyncio.CancelledError:
                # On shutdown the menu can still be visible. Stop retries before
                # releasing the request so it can't reopen the card.
                request_task.cancel()
                raise
            finally:
                # Release the parked request before disconnecting it. Otherwise
                # the server keeps the card open for a possible reconnect.
                await _post_external_elicitation_resolved(client, session_id, elicitation_id)
                if not request_task.done():
                    await asyncio.wait({request_task}, timeout=1.0)
                    request_task.cancel()


__all__ = [
    "CodexHookReviewPrompt",
    "codex_hook_review_elicitation_id",
    "parse_codex_hook_review_prompt",
    "supervise_codex_hook_review_mirror",
]
