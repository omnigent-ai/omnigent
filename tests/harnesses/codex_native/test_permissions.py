"""Codex hook-review prompt parsing and chat-resolution tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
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
