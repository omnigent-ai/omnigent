"""Mirror Codex's startup hook-review prompt into the web approval flow."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING

import httpx

from omnigent.native.elicitation_reattach import HELD_POLL_READ_TIMEOUT_S
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.util.http_retry import retry_wait_seconds, wait_out_rate_limits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from omnigent.inner.terminal import TerminalInstance
    from omnigent.spec.types import AgentSpec

_logger = logging.getLogger(__name__)

# "1" on an agent bundle when the server stores each user's hook-review choice.
CODEX_HOOK_PREFERENCE_HEADER = "X-Omnigent-Codex-Hook-Preference"

_POLL_INTERVAL_S = 0.75
# The screen is polled every _POLL_INTERVAL_S only this long after launch; each
# poll is a terminal capture, so later reviews wait for the pane's quiet edge.
_STARTUP_OBSERVATION_WINDOW_S = 60.0
# A card posted after the window is watched for resolution at this slower rate.
_LATE_CARD_POLL_INTERVAL_S = 2.0
# After the window, failed screen reads are retried this many times in a row (about
# 15 s), then wait for the pane's quiet edge like an empty screen.
_FAILED_READ_RETRIES = 20
# Bounds the re-trust round trip; an app-server that never answers must not stall the mirror.
_RETRUST_TIMEOUT_S = 15.0
# Reading the owner's choice may delay a card by at most this long.
_AUTO_APPROVE_SETTING_TIMEOUT_S = 5.0
# How long Codex gets to close the review after an automatic choice.
_AUTO_APPROVE_CLEAR_TIMEOUT_S = 2.0
_SELECTION_POLL_S = 0.05
_SELECTION_POLLS = 10
_HOOK_COUNT_RE = re.compile(r"(?im)^\s*(\d+)\s+(?:hook is|hooks are)\s+new\s+or\s+changed\.")
_OPTION_RE = re.compile(r"(?m)^\s*(?:(?:›|>|❯)\s*)?(\d+)\.\s*(.*?)\s*$")
_SELECTED_OPTION_RE = re.compile(r"(?m)^\s*[›>❯]\s*(\d+)\.")
# Lines only the review draws. A half-drawn frame can show just one of them.
_REVIEW_LINE_RE = re.compile(
    r"(?im)^\s*(?:hooks need review\s*$|(?:[›>❯]\s*)?(?:\d+\.\s*)?"
    r"(?:trust all and continue|continue without trusting))"
)


def with_codex_hook_preference(spec: AgentSpec) -> AgentSpec:
    """Mark *spec* and its sub-agents as served with the hook-review preference."""
    return replace(
        spec,
        codex_auto_approve_hooks_available=True,
        sub_agents=[with_codex_hook_preference(child) for child in spec.sub_agents],
    )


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
        return hook_review_message(self.hook_count)


class HookTrustStatus(Enum):
    """What Omnigent's own trust write is known to have done when a card is posted."""

    # The listed hooks are untrusted; nothing Omnigent wrote is pending.
    UNTRUSTED = "untrusted"
    # Re-trust found every discovered hook trusted.
    COMMITTED = "committed"
    # Re-trust timed out or failed after its write may have been sent.
    INDETERMINATE = "indeterminate"
    # An automatic "Trust all and continue" was sent, but the review is still up.
    AUTO_APPROVAL_UNCONFIRMED = "auto_approval_unconfirmed"


@dataclass(frozen=True)
class HookReviewCard:
    """Chat card text and the content preview that goes with it."""

    message: str
    content_preview: str


def _hook_count_text(hook_count: int | None) -> str:
    if hook_count is None:
        return "new or changed hooks"
    if hook_count == 1:
        return "1 new or changed hook"
    return f"{hook_count} new or changed hooks"


def hook_review_message(hook_count: int | None) -> str:
    """Return the untrusted-hooks card text for *hook_count* hooks; ``None`` when unknown."""
    return (
        f"Codex needs a decision about {_hook_count_text(hook_count)}. Review the hook "
        "definitions in the terminal before deciding. Approve trusts the listed hooks; "
        "reject continues without trusting them."
    )


def hook_review_card(
    hook_count: int | None, trust: HookTrustStatus = HookTrustStatus.UNTRUSTED
) -> HookReviewCard:
    """Return the card text for a review, given what Omnigent's own trust write has done."""
    count = _hook_count_text(hook_count)
    if trust is HookTrustStatus.COMMITTED:
        return HookReviewCard(
            message=(
                f"Codex needs a decision about {count}. Omnigent already trusted the plugin "
                "hooks it found. Approve trusts every hook in this review; reject leaves any "
                "others untrusted. Review the hook definitions in the terminal before deciding."
            ),
            content_preview=(
                "Trust all and continue, or continue. Plugin hooks Omnigent found are already "
                "trusted."
            ),
        )
    if trust is HookTrustStatus.INDETERMINATE:
        return HookReviewCard(
            message=(
                f"Codex needs a decision about {count}. Omnigent's trust request for plugin "
                "hooks didn't finish and may still complete, so plugin hooks may end up "
                "trusted whatever you choose. Hooks from other sources are never trusted "
                "automatically. Review the hook definitions in the terminal before deciding."
            ),
            content_preview=(
                "Trust all and continue, or continue. Plugin hooks may end up trusted either way."
            ),
        )
    if trust is HookTrustStatus.AUTO_APPROVAL_UNCONFIRMED:
        return HookReviewCard(
            message=(
                f"Codex needs a decision about {count}. Omnigent tried to automatically select "
                '"Trust all and continue". Automatic approval may still apply, so the listed '
                "hooks may end up trusted whatever you choose. Review the hook definitions in "
                "the terminal before deciding."
            ),
            content_preview=(
                "Trust all and continue, or continue. Automatic approval may still apply."
            ),
        )
    return HookReviewCard(
        message=hook_review_message(hook_count),
        content_preview="Trust all and continue, or continue without trusting the hooks.",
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


def _review_ended(prompt: CodexHookReviewPrompt, screen: str | None) -> bool:
    """Whether *prompt* is off *screen*; a failed read or half-drawn frame can't tell."""
    if screen is None:
        return False
    current = parse_codex_hook_review_prompt(screen)
    if current is None:
        return _REVIEW_LINE_RE.search(screen) is None
    return not prompt.same_review(current)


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
    card: HookReviewCard,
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
                "message": card.message,
                "content_preview": card.content_preview,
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
    card: HookReviewCard | None = None,
) -> str | None:
    """Park the prompt in chat, select the choice in the TUI and return the delivered action."""
    action = await _wait_for_hook_review_action(
        client,
        session_id=session_id,
        terminal=terminal,
        prompt=prompt,
        elicitation_id=elicitation_id,
        card=hook_review_card(prompt.hook_count) if card is None else card,
    )
    if action is None:
        return None
    outcome = await _select_hook_review_action(terminal, prompt, action, session_id)
    return action if outcome is _SelectOutcome.SUBMITTED else None


class _SelectOutcome(Enum):
    """How far a choice got in Codex's review menu."""

    #: Enter was never sent, so the review is unanswered.
    NOT_SUBMITTED = "not_submitted"
    SUBMITTED = "submitted"
    #: Sending Enter reported an error, but Codex may still have received it.
    UNCERTAIN = "uncertain"


async def _select_hook_review_action(
    terminal: TerminalInstance,
    prompt: CodexHookReviewPrompt,
    action: str,
    session_id: str,
) -> _SelectOutcome:
    """Move Codex's cursor to *action*'s option, confirm it, and press Enter."""
    current_prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
    if current_prompt is None or not prompt.same_review(current_prompt):
        return _SelectOutcome.NOT_SUBMITTED
    keys = _keys_for_action(current_prompt, action)
    if keys is None:
        _logger.warning(
            "codex hook-review choice could not be selected from the captured screen; session=%s",
            session_id,
        )
        return _SelectOutcome.NOT_SUBMITTED

    for key in keys[:-1]:
        sent = await terminal.send(keys=key)
        if "error" in sent:
            _logger.warning(
                "failed to send codex hook-review key %r; session=%s",
                key,
                session_id,
            )
            return _SelectOutcome.NOT_SUBMITTED
        await asyncio.sleep(_SELECTION_POLL_S)

    expected_option = (
        current_prompt.trust_option if action == "accept" else current_prompt.continue_option
    )
    # Codex can still be drawing the old selection when tmux returns.
    for attempt in range(_SELECTION_POLLS):
        confirmed_prompt = parse_codex_hook_review_prompt(await _read_screen(terminal) or "")
        if confirmed_prompt is None or not prompt.same_review(confirmed_prompt):
            return _SelectOutcome.NOT_SUBMITTED
        if confirmed_prompt.selected_option == expected_option:
            break
        if attempt == _SELECTION_POLLS // 2 and confirmed_prompt.selected_option is not None:
            # Startup can swallow an arrow. A numbered shortcut selects the
            # same row even if a late arrow has already moved the cursor.
            if "error" in await terminal.send(keys=str(expected_option)):
                return _SelectOutcome.NOT_SUBMITTED
        await asyncio.sleep(_SELECTION_POLL_S)
    else:
        _logger.warning("codex hook-review selection was not confirmed; session=%s", session_id)
        return _SelectOutcome.NOT_SUBMITTED

    sent = await terminal.send(keys="Enter")
    if "error" in sent:
        _logger.warning("codex hook-review choice may not have been sent; session=%s", session_id)
        return _SelectOutcome.UNCERTAIN
    return _SelectOutcome.SUBMITTED


class _RetrustGap(Enum):
    """A re-trust that leaves the review's hooks unverified."""

    #: It failed or timed out; its trust write may still have committed.
    FAILED = "failed"
    #: The listing can't account for every hook the review counts.
    INCONCLUSIVE = "inconclusive"


async def _retrust_for_review(
    retrust: Callable[[int | None], Awaitable[list[str] | None]],
    session_id: str,
    hook_count: int | None,
) -> list[str] | _RetrustGap:
    """Re-run trust for plugin hooks added after startup; the keys still untrusted."""
    try:
        keys = await asyncio.wait_for(retrust(hook_count), timeout=_RETRUST_TIMEOUT_S)
        return _RetrustGap.INCONCLUSIVE if keys is None else keys
    except Exception:
        _logger.warning(
            "codex hook re-trust before the review card failed or timed out; session=%s",
            session_id,
            exc_info=True,
        )
        return _RetrustGap.FAILED


async def _should_auto_approve_hooks(client: httpx.AsyncClient, *, session_id: str) -> bool:
    """Whether the session's owner opted in; anything but a clear yes means ask."""
    try:
        # Rate limits and outages fall back to the card instead of being waited out.
        response = await client.get(  # custom-lint: disable=server-call-retry -- fail closed
            "/v1/settings/codex-auto-approve-hooks",
            headers={ORCHESTRATION_SOURCE_HEADER: session_id},
            timeout=_AUTO_APPROVE_SETTING_TIMEOUT_S,
        )
        body = response.json() if response.status_code == 200 else None
    except Exception:
        _logger.debug("codex hook-review setting unavailable", exc_info=True)
        return False
    return isinstance(body, dict) and body.get("enabled") is True


async def _wait_for_review_cleared(
    terminal: TerminalInstance, prompt: CodexHookReviewPrompt, *, poll_interval_s: float
) -> bool:
    """Whether two captures in a row show *prompt* gone before the timeout."""
    cleared_reads = 0
    try:
        async with asyncio.timeout(_AUTO_APPROVE_CLEAR_TIMEOUT_S):
            while True:
                cleared = _review_ended(prompt, await _read_screen(terminal))
                cleared_reads = cleared_reads + 1 if cleared else 0
                if cleared_reads == 2:
                    return True
                await asyncio.sleep(min(poll_interval_s, _SELECTION_POLL_S))
    except TimeoutError:
        return False


class _AutoApproval(Enum):
    """What came of answering a review from its owner's setting."""

    #: The owner hasn't opted in, or the setting couldn't be read.
    OFF = "off"
    #: "Trust all and continue" closed the review.
    ANSWERED = "answered"
    #: The review ended before Omnigent answered it, so someone did in the terminal.
    REVIEW_GONE = "review_gone"
    #: The choice never reached Codex.
    NOT_SENT = "not_sent"
    #: The choice was sent, but the review is still up.
    UNCONFIRMED = "unconfirmed"


async def _auto_approve_review(
    client: httpx.AsyncClient,
    terminal: TerminalInstance,
    prompt: CodexHookReviewPrompt,
    *,
    session_id: str,
    poll_interval_s: float,
) -> _AutoApproval:
    """Answer *prompt* with "Trust all and continue" if the session's owner opted in."""
    opted_in = await _should_auto_approve_hooks(client, session_id=session_id)
    if _review_ended(prompt, await _read_screen(terminal)):
        return _AutoApproval.REVIEW_GONE
    if not opted_in:
        return _AutoApproval.OFF
    outcome = await _select_hook_review_action(terminal, prompt, "accept", session_id)
    if outcome is _SelectOutcome.NOT_SUBMITTED:
        if _review_ended(prompt, await _read_screen(terminal)):
            return _AutoApproval.REVIEW_GONE
        result = _AutoApproval.NOT_SENT
    elif await _wait_for_review_cleared(terminal, prompt, poll_interval_s=poll_interval_s):
        _logger.info("codex hook-review auto-approved by user setting; session=%s", session_id)
        return _AutoApproval.ANSWERED
    else:
        result = _AutoApproval.UNCONFIRMED
    _logger.warning(
        "codex hook-review auto-approval %s; posting a card; session=%s", result.value, session_id
    )
    return result


async def supervise_codex_hook_review_mirror(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    terminal: TerminalInstance,
    poll_interval_s: float = _POLL_INTERVAL_S,
    retrust: Callable[[int | None], Awaitable[list[str] | None]] | None = None,
    auto_approve_hooks_available: bool = False,
) -> None:
    """
    Mirror each live hook-review prompt and keep the terminal the source of truth.

    Before a card is posted, *retrust* re-runs trust for plugin-supplied hooks,
    given the number of hooks the review counts. When the listing accounts for
    them all and nothing is left untrusted, the review is closed in the terminal
    with Continue, which trusts nothing further, and gets no card; otherwise the
    card covers only the hooks still untrusted, such as a project hook that
    appeared mid-session. Codex keeps no record of a decline,
    so once a card ends without an accepted verdict, re-trust stops for this
    session rather than override that answer. The screen is polled during the
    startup window. After it, the supervisor waits for the pane's quiet edges,
    so a review that appears later is still mirrored.

    With *auto_approve_hooks_available*, a review that would get a card first
    reads the session owner's choice. If they opted in, it is answered with
    Trust all, and gets a card only when that can't be confirmed. This stops for
    the session when re-trust does.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _STARTUP_OBSERVATION_WINDOW_S
    pane_quiet = asyncio.Event()

    def _wake_on_pane_quiet() -> None:
        # Runs on the terminal's watcher thread; the loop may already be closed at shutdown.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(pane_quiet.set)

    remove_listener = terminal.add_idle_listener(_wake_on_pane_quiet)
    answered_without_card: CodexHookReviewPrompt | None = None
    # Stays set after a failed re-trust, whose write may still commit, so later
    # cards never claim that trust is settled.
    trust_indeterminate = False
    auto_approve_allowed = auto_approve_hooks_available
    # The review last answered automatically, so one that stays up gets a card.
    auto_approve_tried: CodexHookReviewPrompt | None = None
    auto_approve_sent = False
    failed_reads = 0
    try:
        while True:
            screen = await _read_screen(terminal)
            if screen is None:
                # A failed read shows nothing and the pane may not go quiet again, so
                # read again for a while; a read that keeps failing waits for an edge.
                failed_reads += 1
                if loop.time() < deadline or failed_reads <= _FAILED_READ_RETRIES:
                    await asyncio.sleep(poll_interval_s)
                else:
                    await pane_quiet.wait()
                    pane_quiet.clear()
                    # Each quiet edge gets its own retries.
                    failed_reads = 0
                continue
            failed_reads = 0
            prompt = parse_codex_hook_review_prompt(screen)
            if prompt is None:
                answered_without_card = None
                if _REVIEW_LINE_RE.search(screen) is None:
                    auto_approve_tried = None
                if loop.time() < deadline:
                    await asyncio.sleep(poll_interval_s)
                else:
                    await pane_quiet.wait()
                    pane_quiet.clear()
                continue

            card: HookReviewCard | None = None
            untrusted_count = prompt.hook_count
            already_answered = answered_without_card is not None and (
                answered_without_card.same_review(prompt)
            )
            if already_answered:
                # Re-trust already found nothing left; only the terminal's answer is missing.
                card = hook_review_card(prompt.hook_count, HookTrustStatus.COMMITTED)
            elif retrust is not None:
                still_untrusted = await _retrust_for_review(retrust, session_id, prompt.hook_count)
                if isinstance(still_untrusted, list) and not still_untrusted:
                    # Nothing is left to trust, so close the review with Continue: Trust all
                    # would trust whatever the menu holds, which the listing can't identify.
                    # A review still showing on the next pass gets its card, without re-trust.
                    answered_without_card = prompt
                    await _select_hook_review_action(terminal, prompt, "decline", session_id)
                    await asyncio.sleep(poll_interval_s)
                    continue
                if still_untrusted is _RetrustGap.FAILED:
                    trust_indeterminate = True
                else:
                    # An inconclusive listing keeps the review's own count of hooks.
                    if isinstance(still_untrusted, list):
                        untrusted_count = len(still_untrusted)
                    if not trust_indeterminate:
                        card = hook_review_card(untrusted_count)
            if card is None and trust_indeterminate:
                # A timed-out write may still commit, so this card must not promise that
                # declining prevents trust.
                card = hook_review_card(untrusted_count, HookTrustStatus.INDETERMINATE)

            if auto_approve_allowed and not prompt.same_review(auto_approve_tried):
                approval = await _auto_approve_review(
                    client,
                    terminal,
                    prompt,
                    session_id=session_id,
                    poll_interval_s=poll_interval_s,
                )
                if approval is _AutoApproval.REVIEW_GONE:
                    # As below, an answer given in the terminal must not be undone.
                    retrust = None
                    auto_approve_allowed = False
                    continue
                if approval is not _AutoApproval.OFF:
                    auto_approve_tried = prompt
                    auto_approve_sent = approval is not _AutoApproval.NOT_SENT
                if approval is _AutoApproval.ANSWERED:
                    continue
            if auto_approve_sent and prompt.same_review(auto_approve_tried):
                card = hook_review_card(untrusted_count, HookTrustStatus.AUTO_APPROVAL_UNCONFIRMED)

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
                        card=card,
                    )
                )
                try:
                    while True:
                        await asyncio.sleep(
                            poll_interval_s
                            if loop.time() < deadline
                            else _LATE_CARD_POLL_INTERVAL_S
                        )
                        if _review_ended(prompt, await _read_screen(terminal)):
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
            card_accepted = not request_task.cancelled() and request_task.result() == "accept"
            if not card_accepted:
                # A decline, from the card or the terminal, must not be undone by a
                # later review trusting the same hooks without asking.
                retrust = None
                auto_approve_allowed = False
    finally:
        remove_listener()


__all__ = [
    "CODEX_HOOK_PREFERENCE_HEADER",
    "CodexHookReviewPrompt",
    "codex_hook_review_elicitation_id",
    "parse_codex_hook_review_prompt",
    "supervise_codex_hook_review_mirror",
    "with_codex_hook_preference",
]
