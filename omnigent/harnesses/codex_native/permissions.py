"""Mirror Codex's startup hook-review prompt into the web approval flow."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from omnigent.util.http_retry import wait_out_rate_limits

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)

_POLL_INTERVAL_S = 0.75
_STARTUP_OBSERVATION_WINDOW_S = 60.0
_POST_TIMEOUT_S = 86400.0
_HOOK_COUNT_RE = re.compile(r"(?im)^\s*(\d+)\s+hooks?\s+are\s+new\s+or\s+changed\.")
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


async def _request_hook_review(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    terminal: TerminalInstance,
    prompt: CodexHookReviewPrompt,
    elicitation_id: str,
) -> bool:
    """Park the prompt in chat and return the selected choice to the TUI."""
    attempts = 0

    async def send_request() -> httpx.Response:
        nonlocal attempts
        if attempts and parse_codex_hook_review_prompt(await _read_screen(terminal) or "") is None:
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
            timeout=_POST_TIMEOUT_S,
        )

    try:
        response = await wait_out_rate_limits(send_request)
    except _HookReviewGone:
        return False
    except httpx.HTTPError:
        _logger.exception("codex hook-review request failed; session=%s", session_id)
        return False
    if response.status_code >= 400:
        _logger.warning(
            "codex hook-review request rejected: status=%s body=%s",
            response.status_code,
            response.text[:512],
        )
        return False
    if not response.content:
        return False
    try:
        result = response.json()
    except ValueError:
        _logger.warning("codex hook-review request returned non-JSON")
        return False

    action = result.get("action") if isinstance(result, dict) else None
    if action not in {"accept", "decline", "cancel"}:
        return False

    current_prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
    if current_prompt is None:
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
        await asyncio.sleep(0.05)

    expected_option = (
        current_prompt.trust_option if action == "accept" else current_prompt.continue_option
    )
    confirmed_prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
    if (
        confirmed_prompt is None
        or confirmed_prompt.selected_option != expected_option
        or confirmed_prompt.trust_option != current_prompt.trust_option
        or confirmed_prompt.continue_option != current_prompt.continue_option
    ):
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
    elicitation_id: str | None = None
    request_task: asyncio.Task[bool] | None = None
    retry_after = 0.0
    loop = asyncio.get_running_loop()
    observation_started = loop.time()
    try:
        while True:
            screen = await _read_screen(terminal)
            prompt = parse_codex_hook_review_prompt(screen) if screen is not None else None
            if (
                prompt is None
                and elicitation_id is None
                and loop.time() - observation_started >= _STARTUP_OBSERVATION_WINDOW_S
            ):
                return

            if elicitation_id is not None and screen is not None and prompt is None:
                if request_task is not None and not request_task.done():
                    request_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await request_task
                    request_task = None
                await _post_external_elicitation_resolved(client, session_id, elicitation_id)
                elicitation_id = None

            if (
                prompt is not None
                and elicitation_id is None
                and request_task is None
                and loop.time() >= retry_after
            ):
                elicitation_id = codex_hook_review_elicitation_id(session_id)
                request_task = asyncio.create_task(
                    _request_hook_review(
                        client,
                        session_id=session_id,
                        terminal=terminal,
                        prompt=prompt,
                        elicitation_id=elicitation_id,
                    )
                )

            if request_task is not None and request_task.done():
                try:
                    delivered = request_task.result()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.exception(
                        "codex hook-review request task failed; session=%s", session_id
                    )
                    delivered = False
                request_task = None
                if not delivered:
                    elicitation_id = None
                    retry_after = loop.time() + 1.0

            await asyncio.sleep(poll_interval_s)
    finally:
        if request_task is not None and not request_task.done():
            request_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request_task
        if elicitation_id is not None:
            await _post_external_elicitation_resolved(client, session_id, elicitation_id)


__all__ = [
    "CodexHookReviewPrompt",
    "codex_hook_review_elicitation_id",
    "parse_codex_hook_review_prompt",
    "supervise_codex_hook_review_mirror",
]
