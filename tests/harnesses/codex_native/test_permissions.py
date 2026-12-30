"""Codex hook-review prompt parsing and chat-resolution tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

import omnigent.harnesses.codex_native.permissions as permissions
from omnigent.harnesses.codex_native.app_server import trust_plugin_codex_hooks
from omnigent.harnesses.codex_native.permissions import (
    _post_external_elicitation_resolved,
    _request_hook_review,
    parse_codex_hook_review_prompt,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from tests._helpers.polling import poll_until_async
from tests.harnesses.codex_native._hook_review_support import (
    HOOK_REVIEW_SCREEN,
    ONE_HOOK_REVIEW_SCREEN,
    HookReviewTerminal,
    run_hook_review_mirror_until,
)
from tests.harnesses.codex_native.app_server._support import _CWD, _FakeCodexClient, _hook


class _Client:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def post(self, url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
        self.posts.append((url, json))
        return self.response


@pytest.fixture(autouse=True)
def fast_late_card_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep card-resolution polls quick for tests that start past the startup window."""
    monkeypatch.setattr(permissions, "_LATE_CARD_POLL_INTERVAL_S", 0.01)


def test_parse_hook_review_screen_with_options_and_count() -> None:
    prompt = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN)
    assert prompt is not None
    assert prompt.hook_count == 3
    assert prompt.selected_option == 1
    assert prompt.trust_option == 2
    assert prompt.continue_option == 3
    assert "Approve trusts the listed hooks" in prompt.message

    single = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN.replace("3 hooks are", "1 hook is"))
    assert single is not None and single.hook_count == 1


def test_does_not_classify_partial_or_unrelated_terminal_text() -> None:
    assert parse_codex_hook_review_prompt("Hooks need review\n") is None
    assert parse_codex_hook_review_prompt("Trust all and continue\n") is None


@pytest.mark.parametrize(
    ("action", "expected_keys"),
    [
        ("accept", ["Down", "Enter"]),
        ("decline", ["Down", "Down", "Enter"]),
    ],
)
async def test_web_verdict_selects_codex_hook_review_option(
    action: str, expected_keys: list[str]
) -> None:
    client = _Client(httpx.Response(200, json={"action": action}))
    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    prompt = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN)
    assert prompt is not None

    delivered = await _request_hook_review(
        client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        prompt=prompt,
        elicitation_id="elicit_test",
    )

    assert delivered
    assert terminal.sent == expected_keys
    url, payload = client.posts[0]
    assert url == "/v1/sessions/conv_test/hooks/native-permission-request"
    assert payload["policy_name"] == "codex_native_hook_review"


@pytest.mark.parametrize(
    "screen", ["Codex is ready", HOOK_REVIEW_SCREEN.replace("3 hooks", "4 hooks")]
)
async def test_verdict_does_not_send_keys_after_terminal_prompt_changes(screen: str) -> None:
    client = _Client(httpx.Response(200, json={"action": "accept"}))
    terminal = HookReviewTerminal(screen)
    prompt = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN)
    assert prompt is not None

    delivered = await _request_hook_review(
        client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        prompt=prompt,
        elicitation_id="elicit_test",
    )

    assert not delivered
    assert terminal.sent == []


@pytest.mark.parametrize("lost_arrow", [False, True])
async def test_approval_waits_for_codex_to_redraw_the_selection(lost_arrow: bool) -> None:
    class SlowTerminal(HookReviewTerminal):
        stale_frame = True

        async def read(self, *, join_wrapped: bool) -> dict[str, str]:
            if self.sent == ["Down"] and self.stale_frame:
                self.stale_frame = False
                if lost_arrow:
                    self.selected_option = 1
                return {"screen": HOOK_REVIEW_SCREEN}
            return await super().read(join_wrapped=join_wrapped)

    terminal = SlowTerminal(HOOK_REVIEW_SCREEN)
    prompt = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN)
    assert prompt is not None
    delivered = await _request_hook_review(
        _Client(httpx.Response(200, json={"action": "accept"})),  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        prompt=prompt,
        elicitation_id="elicit_test",
    )
    assert delivered
    assert terminal.sent == (["Down", "2", "Enter"] if lost_arrow else ["Down", "Enter"])


@pytest.mark.parametrize("stale", [False, True])
async def test_rate_limited_review_retries_only_while_prompt_is_present(
    monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    import omnigent.util.http_retry as retry

    calls = 0

    async def no_wait(_delay: float) -> None:
        pass

    async def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"action": "accept"})

    monkeypatch.setattr(retry, "_sleep", no_wait)
    terminal = HookReviewTerminal("Codex is ready" if stale else HOOK_REVIEW_SCREEN)
    prompt = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN)
    assert prompt is not None
    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as client:
        delivered = await _request_hook_review(
            client,
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            prompt=prompt,
            elicitation_id="elicit_test",
        )
    assert delivered == (None if stale else "accept")
    assert calls == (1 if stale else 2)
    assert terminal.sent == ([] if stale else ["Down", "Enter"])


async def test_rate_limited_resolution_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.util.http_retry as retry

    calls = 0

    async def no_wait(_delay: float) -> None:
        pass

    async def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429 if calls == 1 else 200)

    monkeypatch.setattr(retry, "_sleep", no_wait)
    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as client:
        await _post_external_elicitation_resolved(client, "conv_test", "elicit_test")
    assert calls == 2


@pytest.mark.parametrize("interruption", ["disconnect", "gateway", "empty"])
async def test_supervisor_reconnects_the_same_card_and_applies_its_verdict(
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    requests: list[dict[str, Any]] = []
    resolved: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.path.endswith("/events"):
            resolved.append(payload["data"]["elicitation_id"])
            return httpx.Response(200)
        requests.append(payload)
        if len(requests) == 1:
            if interruption == "disconnect":
                raise httpx.ReadError("lost response")
            return httpx.Response(504 if interruption == "gateway" else 200)
        return httpx.Response(200, json={"action": "accept"})

    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    monkeypatch.setattr(permissions, "retry_wait_seconds", lambda *_args, **_kwargs: 0)
    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as client:
        await run_hook_review_mirror_until(
            terminal.answered.is_set,
            client=client,
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            poll_interval_s=0.01,
        )

    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert terminal.sent == ["Down", "Enter"]
    assert resolved == [requests[0]["elicitation_id"]]


async def test_failed_delivery_does_not_reopen_the_same_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UnresponsiveTerminal(HookReviewTerminal):
        async def send(self, *, keys: str) -> dict[str, str]:
            self.sent.append(keys)
            return {"error": "key not delivered"}

    later = HOOK_REVIEW_SCREEN.replace("3 hooks", "4 hooks")
    terminal = UnresponsiveTerminal(*[HOOK_REVIEW_SCREEN] * 6, *[later] * 6, "Codex is ready")
    client = _Client(httpx.Response(200, json={"action": "accept"}))
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    await run_hook_review_mirror_until(
        lambda: len(terminal.sent) >= 2,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0,
    )

    first, second = [
        payload for url, payload in client.posts if url.endswith("/native-permission-request")
    ]
    assert first["elicitation_id"] != second["elicitation_id"]
    assert "3 new or changed hooks" in first["message"]
    assert "4 new or changed hooks" in second["message"]
    assert terminal.sent == ["Down", "Down"]


@pytest.mark.parametrize("shutdown", [False, True])
async def test_supervisor_releases_the_pending_card(
    monkeypatch: pytest.MonkeyPatch,
    shutdown: bool,
) -> None:
    terminal = (
        HookReviewTerminal(HOOK_REVIEW_SCREEN)
        if shutdown
        else HookReviewTerminal(HOOK_REVIEW_SCREEN, "Codex is ready")
    )
    parked = asyncio.Event()
    released = asyncio.Event()
    events: list[tuple[str, str]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.path.endswith("/events"):
            events.append((payload["type"], payload["data"]["elicitation_id"]))
            released.set()
        else:
            events.append(("parked", payload["elicitation_id"]))
            parked.set()
            try:
                await released.wait()
            finally:
                events.append(("disconnected", payload["elicitation_id"]))
        return httpx.Response(200)

    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    monkeypatch.setattr(permissions, "retry_wait_seconds", lambda *_args, **_kwargs: 0)
    async with (
        httpx.AsyncClient(
            base_url="https://example.test", transport=httpx.MockTransport(respond)
        ) as client,
        asyncio.timeout(5),
    ):
        supervisor = asyncio.create_task(
            permissions.supervise_codex_hook_review_mirror(
                client=client,
                session_id="conv_test",
                terminal=terminal,  # type: ignore[arg-type]
                poll_interval_s=0,
            )
        )
        await parked.wait()
        if shutdown:
            supervisor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await supervisor
        else:
            await poll_until_async(lambda: len(events) == 3)
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor

    elicitation_id = events[0][1]
    assert events == [
        ("parked", elicitation_id),
        ("external_elicitation_resolved", elicitation_id),
        ("disconnected", elicitation_id),
    ]
    assert terminal.sent == []


@pytest.mark.parametrize("first_read_fails", [False, True], ids=["read-ok", "read-fails"])
async def test_review_after_the_startup_window_still_gets_a_card(
    monkeypatch: pytest.MonkeyPatch, first_read_fails: bool
) -> None:
    """
    A review that appears after the startup window is still mirrored.

    The window only bounds the screen polling. Once it has passed, the next
    pane-quiet edge brings the review in, so a hook that lands late is not left
    waiting on a menu nobody can see, even when the read after that edge fails.
    """
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    terminal = HookReviewTerminal("Codex is ready")
    client = _Client(httpx.Response(200, json={"action": "accept"}))

    async def review_appears_late() -> None:
        await poll_until_async(lambda: terminal.reads >= 1)
        failed_read: list[str | Exception] = (
            [RuntimeError("tmux busy")] if first_read_fails else []
        )
        terminal.screens = [*failed_read, HOOK_REVIEW_SCREEN]
        terminal.pane_went_quiet()

    reviewer = asyncio.create_task(review_appears_late())
    await run_hook_review_mirror_until(
        terminal.answered.is_set,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
    )
    await reviewer

    cards = [
        payload for url, payload in client.posts if url.endswith("/native-permission-request")
    ]
    assert len(cards) == 1
    assert "3 new or changed hooks" in cards[0]["message"]
    assert terminal.sent == ["Down", "Enter"]


@pytest.mark.parametrize("edge_read_fails", [False, True], ids=["edge-read-ok", "edge-read-fails"])
async def test_reads_that_keep_failing_after_the_window_wait_for_a_quiet_edge(
    monkeypatch: pytest.MonkeyPatch, edge_read_fails: bool
) -> None:
    """
    After the startup window, failed reads are retried only up to the cap.

    Past it, the mirror stops capturing the pane until it next goes quiet, and the
    review that edge shows still gets its card, even when the edge's first read fails.
    """
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    monkeypatch.setattr(permissions, "_FAILED_READ_RETRIES", 2)
    terminal = HookReviewTerminal(RuntimeError("tmux busy"))
    client = _Client(httpx.Response(200, json={"action": "accept"}))
    reads_while_waiting: list[int] = []

    async def review_appears_on_the_next_edge() -> None:
        await poll_until_async(lambda: terminal.reads >= 3)
        await asyncio.sleep(0.2)
        reads_while_waiting.append(terminal.reads)
        failed_read: list[str | Exception] = [RuntimeError("tmux busy")] if edge_read_fails else []
        terminal.screens = [*failed_read, HOOK_REVIEW_SCREEN]
        terminal.pane_went_quiet()

    reviewer = asyncio.create_task(review_appears_on_the_next_edge())
    await run_hook_review_mirror_until(
        terminal.answered.is_set,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
    )
    await reviewer

    # The first read and two retries fail; then nothing is read for 20 poll intervals.
    assert reads_while_waiting == [3]
    cards = [
        payload for url, payload in client.posts if url.endswith("/native-permission-request")
    ]
    assert len(cards) == 1
    assert terminal.sent == ["Down", "Enter"]


async def test_retrust_that_never_answers_times_out_to_a_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A re-trust that never returns does not stall the mirror; the card goes up instead.

    The card then covers the menu as shown, since no re-trust result is known.
    """
    monkeypatch.setattr(permissions, "_RETRUST_TIMEOUT_S", 0.01)
    never_answers = asyncio.Event()

    async def retrust(_hook_count: int | None) -> list[str]:
        await never_answers.wait()
        return []

    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    client = _Client(httpx.Response(200, json={"action": "accept"}))
    await run_hook_review_mirror_until(
        terminal.answered.is_set,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=retrust,
    )

    cards = [
        payload for url, payload in client.posts if url.endswith("/native-permission-request")
    ]
    assert len(cards) == 1
    assert "3 new or changed hooks" in cards[0]["message"]
    assert terminal.sent == ["Down", "Enter"]


async def test_review_gone_after_a_failed_key_press_gets_no_card() -> None:
    """
    Nothing is left untrusted, the key press fails, and the menu then closes.

    The runner must not mirror the stale menu as a card. The next pass re-reads
    the screen, finds it closed, and posts nothing.
    """

    class RefusedKeysTerminal(HookReviewTerminal):
        async def send(self, *, keys: str) -> dict[str, str]:
            self.sent.append(keys)
            return {"error": "key not delivered"}

    async def nothing_untrusted(_hook_count: int | None) -> list[str]:
        return []

    terminal = RefusedKeysTerminal(HOOK_REVIEW_SCREEN, HOOK_REVIEW_SCREEN, "Codex is ready")
    client = _Client(httpx.Response(200, json={"action": "accept"}))
    await run_hook_review_mirror_until(
        lambda: terminal.reads >= 4,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=nothing_untrusted,
    )

    cards = [url for url, _ in client.posts if url.endswith("/native-permission-request")]
    assert cards == []
    assert terminal.sent == ["Down"]


async def test_declined_card_stops_later_reviews_from_retrusting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Once a person declines a card, a later review asks again instead of trusting silently.

    Codex keeps no record of the decline, so the next review lists the same hooks.
    A second re-trust would trust them without asking and answer that review.
    """
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    retrust_calls = 0

    async def retrust(_hook_count: int | None) -> list[str]:
        nonlocal retrust_calls
        retrust_calls += 1
        return ["project:hook"] if retrust_calls == 1 else []

    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    client = _Client(httpx.Response(200, json={"action": "decline"}))

    def card_count() -> int:
        return sum(url.endswith("/native-permission-request") for url, _ in client.posts)

    async def review_returns_after_the_decline() -> None:
        # Show the next menu only once the first card has released its request;
        # before that, the first card's poll could read the menu and never finish.
        await poll_until_async(lambda: any(url.endswith("/events") for url, _ in client.posts))
        terminal.selected_option = 1
        terminal.screens = [HOOK_REVIEW_SCREEN]
        terminal.pane_went_quiet()

    reviewer = asyncio.create_task(review_returns_after_the_decline())
    await run_hook_review_mirror_until(
        lambda: card_count() >= 2,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=retrust,
    )
    await reviewer

    assert retrust_calls == 1
    assert card_count() == 2


_PLUGIN_COMMAND = "bash /home/user/.codex/plugins/refresh/hook.sh"


def _plugin_hook() -> dict[str, Any]:
    return _hook("plugin", _PLUGIN_COMMAND, "untrusted", "sha256:plugin", source="plugin")


def _cards(client: _Client) -> list[dict[str, Any]]:
    return [payload for url, payload in client.posts if url.endswith("/native-permission-request")]


def _trust_states(codex: _FakeCodexClient) -> dict[str, str]:
    return {hook["key"]: hook["trustStatus"] for hook in codex.hooks}


class _FirstKeyRefusedTerminal(HookReviewTerminal):
    """Refuses the first key press, as tmux does when the pane isn't taking input."""

    async def send(self, *, keys: str) -> dict[str, str]:
        if not self.sent:
            self.sent.append(keys)
            return {"error": "key not delivered"}
        return await super().send(keys=keys)


async def test_committed_trust_card_does_not_promise_that_decline_blocks_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Trust committed, then the accept key press was refused and the menu stayed up.

    The next pass posts a card without re-trusting. Declining that card cannot undo
    the committed trust, so the card must not say it can.
    """
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    codex = _FakeCodexClient(hooks=[], late_hooks=[_plugin_hook()])
    codex.reveal_late_hooks()
    terminal = _FirstKeyRefusedTerminal(ONE_HOOK_REVIEW_SCREEN)
    client = _Client(httpx.Response(200, json={"action": "decline"}))

    await run_hook_review_mirror_until(
        terminal.answered.is_set,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=lambda hook_count: trust_plugin_codex_hooks(
            codex.request, cwd=_CWD, review_hook_count=hook_count
        ),
    )

    cards = _cards(client)
    assert len(cards) == 1
    assert "already trusted" in cards[0]["message"]
    assert "continues without trusting them" not in cards[0]["message"]
    assert "continue without trusting" not in cards[0]["content_preview"]
    assert _trust_states(codex) == {"plugin": "trusted"}
    assert terminal.sent == ["Down", "Down", "Down", "Enter"]


async def test_timed_out_trust_card_does_not_promise_that_decline_blocks_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The re-trust write reached the app-server, but its response never came back.

    The fake commits the write before it stalls, so the card shows the worst case:
    the plugin hook is already trusted. A later review, after the card is declined
    and re-trust has stopped, must still say so, since the write may land late.
    """
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    monkeypatch.setattr(permissions, "_RETRUST_TIMEOUT_S", 0.01)
    codex = _FakeCodexClient(hooks=[], late_hooks=[_plugin_hook()], stall_on_trust=True)
    codex.reveal_late_hooks()
    terminal = HookReviewTerminal(ONE_HOOK_REVIEW_SCREEN)
    client = _Client(httpx.Response(200, json={"action": "decline"}))

    async def review_returns_after_the_decline() -> None:
        await poll_until_async(lambda: any(url.endswith("/events") for url, _ in client.posts))
        terminal.selected_option = 1
        terminal.screens = [ONE_HOOK_REVIEW_SCREEN]
        terminal.pane_went_quiet()

    reviewer = asyncio.create_task(review_returns_after_the_decline())
    await run_hook_review_mirror_until(
        lambda: len(_cards(client)) >= 2,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=lambda hook_count: trust_plugin_codex_hooks(
            codex.request, cwd=_CWD, review_hook_count=hook_count
        ),
    )
    await reviewer

    first, second = _cards(client)[:2]
    for card in (first, second):
        assert "may end up trusted whatever you choose" in card["message"]
        assert "without trusting" not in card["message"]
    assert _trust_states(codex) == {"plugin": "trusted"}


async def test_trust_write_that_lands_after_a_decline_was_announced_on_the_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out trust write can still land after the card is declined; the card warned so."""
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    monkeypatch.setattr(permissions, "_RETRUST_TIMEOUT_S", 0.01)
    landing = asyncio.Event()
    codex = _FakeCodexClient(hooks=[], late_hooks=[_plugin_hook()], land_trust_after=landing)
    codex.reveal_late_hooks()
    terminal = HookReviewTerminal(ONE_HOOK_REVIEW_SCREEN)
    client = _Client(httpx.Response(200, json={"action": "decline"}))

    await run_hook_review_mirror_until(
        terminal.answered.is_set,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=lambda hook_count: trust_plugin_codex_hooks(
            codex.request, cwd=_CWD, review_hook_count=hook_count
        ),
    )
    assert _trust_states(codex) == {"plugin": "untrusted"}
    landing.set()
    await asyncio.gather(*codex._landings)

    assert _trust_states(codex) == {"plugin": "trusted"}
    (card,) = _cards(client)
    assert "may end up trusted whatever you choose" in card["message"]
    assert "Hooks from other sources are never trusted automatically" in card["message"]
    assert "either way" in card["content_preview"]


async def test_after_an_unfinished_trust_write_later_cards_keep_the_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once a trust write didn't finish, a later re-trust's count card still warns about it."""
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)
    monkeypatch.setattr(permissions, "_RETRUST_TIMEOUT_S", 0.01)
    codex = _FakeCodexClient(
        hooks=[], late_hooks=[_plugin_hook()], flip_on_trust=False, stall_on_trust=True
    )
    codex.reveal_late_hooks()
    terminal = HookReviewTerminal(ONE_HOOK_REVIEW_SCREEN)
    client = _Client(httpx.Response(200, json={"action": "accept"}))

    async def review_returns_after_the_approval() -> None:
        await poll_until_async(lambda: any(url.endswith("/events") for url, _ in client.posts))
        codex.stall_on_trust = False
        terminal.selected_option = 1
        terminal.screens = [ONE_HOOK_REVIEW_SCREEN]
        terminal.pane_went_quiet()

    reviewer = asyncio.create_task(review_returns_after_the_approval())
    await run_hook_review_mirror_until(
        lambda: len(_cards(client)) >= 2,
        client=client,  # type: ignore[arg-type]
        session_id="conv_test",
        terminal=terminal,  # type: ignore[arg-type]
        poll_interval_s=0.01,
        retrust=lambda hook_count: trust_plugin_codex_hooks(
            codex.request, cwd=_CWD, review_hook_count=hook_count
        ),
    )
    await reviewer

    first, second = _cards(client)[:2]
    assert "about 1 new or changed hook." in first["message"]
    assert "about 1 new or changed hook." in second["message"]
    for card in (first, second):
        assert "may end up trusted whatever you choose" in card["message"]


async def test_half_drawn_frame_does_not_end_the_card() -> None:
    """A redraw caught midway still shows part of the menu, so its card stays up."""
    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    posts: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path.rsplit("/", 1)[-1])
        if posts[-1] == "events":
            return httpx.Response(200)
        terminal.screens = ["Hooks need review", "  2. Trust all and continue", HOOK_REVIEW_SCREEN]
        await poll_until_async(lambda: len(terminal.screens) == 1)
        return httpx.Response(200, json={"action": "accept"})

    async with httpx.AsyncClient(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as client:
        await run_hook_review_mirror_until(
            lambda: "events" in posts,
            client=client,
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            poll_interval_s=0.01,
        )
    assert posts == ["native-permission-request", "events"]
    assert terminal.sent == ["Down", "Enter"]


class _HookSettingServer:
    """
    Answers the mirror's read of the owner's hook-review setting, and its cards.

    :param setting: Builds the answer to each read of the setting.
    :param verdict: The action every card gets.
    """

    def __init__(self, setting: Callable[[], httpx.Response], verdict: str = "accept") -> None:
        self.setting = setting
        self.verdict = verdict
        self.reads: list[httpx.Request] = []
        self.cards: list[dict[str, Any]] = []
        self.released = 0

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.reads.append(request)
            return self.setting()
        if request.url.path.endswith("/events"):
            self.released += 1
            return httpx.Response(200)
        self.cards.append(json.loads(request.content))
        return httpx.Response(200, json={"action": self.verdict})

    async def run_mirror_until(
        self, done: Callable[[], object], terminal: HookReviewTerminal, **kwargs: Any
    ) -> None:
        """Run the mirror as a runner whose server offers the setting."""
        async with httpx.AsyncClient(
            base_url="https://example.test", transport=httpx.MockTransport(self.respond)
        ) as client:
            await run_hook_review_mirror_until(
                done,
                client=client,
                session_id="conv_test",
                terminal=terminal,
                **{"poll_interval_s": 0.001, "auto_approve_hooks_available": True, **kwargs},
            )


def _opted_in() -> httpx.Response:
    return httpx.Response(200, json={"enabled": True})


class _FirstEnterTerminal(HookReviewTerminal):
    """
    Shows *screens* after the first Enter instead of closing the review.

    :param send_error: Report that Enter failed, as tmux can after delivering it.
    """

    def __init__(self, *screens: str, send_error: bool = False) -> None:
        super().__init__(HOOK_REVIEW_SCREEN)
        self.after_enter = list(screens)
        self.send_error = send_error

    async def send(self, *, keys: str) -> dict[str, str]:
        if keys != "Enter" or not self.after_enter:
            return await super().send(keys=keys)
        self.sent.append(keys)
        self.screens, self.after_enter = self.after_enter, []
        return {"error": "key may be lost"} if self.send_error else {"status": "sent"}


@pytest.mark.parametrize("send_error", [False, True], ids=["enter-sent", "enter-unsure"])
async def test_opted_in_reviews_are_trusted_without_a_card(send_error: bool) -> None:
    """
    Each review is answered, including a later one that looks the same.

    The review closing is what counts, even when sending Enter reported an error.
    """
    server = _HookSettingServer(_opted_in)
    terminal = _FirstEnterTerminal(
        *["Codex is ready"] * 3, HOOK_REVIEW_SCREEN, send_error=send_error
    )
    # Well past the reads that confirm each one closed, a card would have been posted.
    await server.run_mirror_until(lambda: terminal.reads >= 30, terminal)

    assert terminal.sent == ["Down", "Enter", "Enter"]
    assert (server.cards, server.released) == ([], 0)
    assert len(server.reads) == 2
    for read in server.reads:
        assert read.url.path == "/v1/settings/codex-auto-approve-hooks"
        assert read.headers[ORCHESTRATION_SOURCE_HEADER] == "conv_test"
        assert read.extensions["timeout"]["read"] == 5.0


def _unreachable() -> httpx.Response:
    raise httpx.ConnectError("server unreachable")


@pytest.mark.parametrize(
    "setting",
    [
        pytest.param(lambda: httpx.Response(200, json={"enabled": False}), id="off"),
        pytest.param(lambda: httpx.Response(404), id="older-server"),
        pytest.param(lambda: httpx.Response(429), id="rate-limited"),
        pytest.param(lambda: httpx.Response(500), id="server-error"),
        pytest.param(_unreachable, id="unreachable"),
        pytest.param(lambda: httpx.Response(200, content=b"{"), id="not-json"),
        pytest.param(lambda: httpx.Response(200, json=[True]), id="not-an-object"),
        pytest.param(lambda: httpx.Response(200, json={"enabled": "true"}), id="string"),
        pytest.param(lambda: httpx.Response(200, json={"enabled": 1}), id="number"),
        pytest.param(None, id="not-offered"),
    ],
)
async def test_anything_but_a_clear_opt_in_posts_the_usual_card(
    setting: Callable[[], httpx.Response] | None,
) -> None:
    server = _HookSettingServer(setting or _opted_in)
    terminal = HookReviewTerminal(HOOK_REVIEW_SCREEN)
    await server.run_mirror_until(
        lambda: server.released, terminal, auto_approve_hooks_available=setting is not None
    )
    assert len(server.reads) == (setting is not None)
    (card,) = server.cards
    assert card["content_preview"].endswith("continue without trusting the hooks.")
    assert terminal.sent == ["Down", "Enter"]


@pytest.mark.parametrize(
    ("make_terminal", "warns", "sent"),
    [
        pytest.param(
            lambda: _FirstKeyRefusedTerminal(HOOK_REVIEW_SCREEN),
            False,
            ["Down", "Down", "Enter"],
            id="key-refused",
        ),
        pytest.param(
            lambda: _FirstEnterTerminal(HOOK_REVIEW_SCREEN),
            True,
            ["Down", "Enter", "Enter"],
            id="enter-swallowed",
        ),
        pytest.param(
            lambda: _FirstEnterTerminal(HOOK_REVIEW_SCREEN, send_error=True),
            True,
            ["Down", "Enter", "Enter"],
            id="enter-unsure",
        ),
        pytest.param(
            lambda: _FirstEnterTerminal(
                "Hooks need review", "Hooks need review", HOOK_REVIEW_SCREEN
            ),
            True,
            ["Down", "Enter", "Enter"],
            id="half-drawn",
        ),
        pytest.param(
            lambda: _FirstEnterTerminal("Codex is ready", "Codex is ready", HOOK_REVIEW_SCREEN),
            True,
            ["Down", "Enter", "Enter"],
            id="review-returns",
        ),
    ],
)
async def test_unconfirmed_auto_approval_falls_back_to_one_card(
    monkeypatch: pytest.MonkeyPatch,
    make_terminal: Callable[[], HookReviewTerminal],
    warns: bool,
    sent: list[str],
) -> None:
    """
    The review is tried once, then asked about.

    Once Enter was sent the hooks may end up trusted, so the card must not promise
    that declining prevents it.
    """
    monkeypatch.setattr(permissions, "_AUTO_APPROVE_CLEAR_TIMEOUT_S", 0.1)
    server, terminal = _HookSettingServer(_opted_in), make_terminal()
    await server.run_mirror_until(lambda: server.released, terminal)

    assert len(server.reads) == 1
    (card,) = server.cards
    assert ("may end up trusted whatever you choose" in card["message"]) is warns
    assert ("continues without trusting them" in card["message"]) is not warns
    assert terminal.sent == sent


@pytest.mark.parametrize(
    ("answered", "opted_in", "sent"),
    [
        ("while-reading-setting", True, []),
        ("while-reading-setting", False, []),
        ("while-selecting", True, ["Down"]),
        ("on-the-card", False, ["Down", "Down", "Enter"]),
    ],
)
async def test_a_persons_answer_stops_auto_approval_for_the_session(
    monkeypatch: pytest.MonkeyPatch, answered: str, opted_in: bool, sent: list[str]
) -> None:
    """
    A later review gets a card, even if the owner's setting would now say yes.

    Codex keeps no record of a decline, so trusting the next review automatically
    could undo it. An answer in the terminal gets no card of its own.
    """
    monkeypatch.setattr(permissions, "_STARTUP_OBSERVATION_WINDOW_S", 0)

    class Terminal(HookReviewTerminal):
        async def send(self, *, keys: str) -> dict[str, str]:
            result = await super().send(keys=keys)
            if answered == "while-selecting" and len(self.sent) == 1:
                self.screens = ["Codex is ready"]
            return result

    terminal = Terminal(HOOK_REVIEW_SCREEN)
    retrusts: list[int | None] = []

    def setting() -> httpx.Response:
        if answered == "while-reading-setting":
            terminal.screens = ["Codex is ready"]
        return httpx.Response(200, json={"enabled": opted_in or len(server.reads) > 1})

    async def retrust(hook_count: int | None) -> list[str]:
        retrusts.append(hook_count)
        return ["project:hook"]

    server = _HookSettingServer(setting, verdict="decline")
    cards_before = int(answered == "on-the-card")

    async def later_review() -> None:
        await poll_until_async(
            lambda: terminal.screens == ["Codex is ready"] and server.released == cards_before
        )
        terminal.selected_option = 1
        terminal.screens = [HOOK_REVIEW_SCREEN.replace("3 hooks", "4 hooks")]
        terminal.pane_went_quiet()

    reviewer = asyncio.create_task(later_review())
    await server.run_mirror_until(
        lambda: reviewer.done() and server.released > cards_before, terminal, retrust=retrust
    )
    await reviewer

    # One more would be a stale card for the review that was already answered.
    assert len(server.cards) == cards_before + 1
    assert "4 new or changed hooks" in server.cards[-1]["message"]
    assert (len(server.reads), retrusts) == (1, [3])
    assert terminal.sent == [*sent, "Down", "Down", "Enter"]


@pytest.mark.parametrize(
    ("untrusted", "make_terminal", "reads", "sent"),
    [
        pytest.param(
            [],
            lambda: HookReviewTerminal(HOOK_REVIEW_SCREEN),
            0,
            ["Down", "Down", "Enter"],
            id="settled",
        ),
        pytest.param(
            ["project:hook"],
            lambda: HookReviewTerminal(HOOK_REVIEW_SCREEN),
            1,
            ["Down", "Enter"],
            id="hook-left",
        ),
        pytest.param(
            [],
            lambda: _FirstEnterTerminal(HOOK_REVIEW_SCREEN),
            1,
            ["Down", "Down", "Enter", "Up", "Enter"],
            id="continue-swallowed",
        ),
    ],
)
async def test_setting_is_consulted_only_if_retrust_leaves_a_card_to_post(
    untrusted: list[str],
    make_terminal: Callable[[], HookReviewTerminal],
    reads: int,
    sent: list[str],
) -> None:
    async def retrust(_hook_count: int | None) -> list[str]:
        return untrusted

    server, terminal = _HookSettingServer(_opted_in), make_terminal()
    await server.run_mirror_until(terminal.answered.is_set, terminal, retrust=retrust)

    assert len(server.reads) == reads
    assert server.cards == []
    assert terminal.sent == sent


@pytest.mark.parametrize(
    "interruption",
    [RuntimeError("tmux busy"), "Hooks need review", HOOK_REVIEW_SCREEN],
    ids=["failed-read", "half-drawn", "still-up"],
)
async def test_review_is_closed_only_after_two_clear_reads_in_a_row(
    interruption: str | Exception,
) -> None:
    """Ordinary output that mentions the menu's wording mid-line counts as clear."""
    prompt = parse_codex_hook_review_prompt(HOOK_REVIEW_SCREEN)
    assert prompt is not None
    mentions_menu = "I chose trust all and continue for the new hook."
    terminal = HookReviewTerminal("Codex is ready", interruption, mentions_menu, "Codex is ready")
    assert await permissions._wait_for_review_cleared(
        terminal,  # type: ignore[arg-type]
        prompt,
        poll_interval_s=0,
    )
    assert terminal.reads == 4
