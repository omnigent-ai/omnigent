"""Codex hook-review prompt parsing and chat-resolution tests."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native.permissions import (
    _post_external_elicitation_resolved,
    _request_hook_review,
    parse_codex_hook_review_prompt,
)

_HOOK_REVIEW = (
    "Hooks need review\n"
    "3 hooks are new or changed.\n"
    "› 1. Review hooks\n"
    "  2. Trust all and continue\n"
    "  3. Continue without trusting (hooks won't run)\n"
)


class _Response:
    def __init__(self, payload: dict[str, Any], content: bytes = b"{}") -> None:
        self.status_code = 200
        self.content = content
        self.text = ""
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _Client:
    def __init__(self, response: _Response) -> None:
        self.response = response
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def post(self, url: str, *, json: dict[str, Any], **_kwargs: Any) -> _Response:
        self.posts.append((url, json))
        return self.response


class _Terminal:
    def __init__(self, *screens: str) -> None:
        self.screens = list(screens)
        self.sent: list[str] = []
        self.selected_option = 1

    async def read(self, *, join_wrapped: bool) -> dict[str, str]:
        assert join_wrapped
        screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        if "Hooks need review" in screen:
            lines = []
            for line in screen.splitlines():
                match = re.match(r"\s*[›>❯]?\s*(\d+)\.(.*)", line)
                if match:
                    option = int(match.group(1))
                    marker = "›" if option == self.selected_option else " "
                    line = f"{marker} {option}.{match.group(2)}"
                lines.append(line)
            screen = "\n".join(lines)
        return {"screen": screen}

    async def send(self, *, keys: str) -> dict[str, str]:
        self.sent.append(keys)
        if keys == "Down":
            self.selected_option += 1
        elif keys == "Up":
            self.selected_option -= 1
        return {"status": "sent"}


def test_parse_hook_review_screen_with_options_and_count() -> None:
    prompt = parse_codex_hook_review_prompt(_HOOK_REVIEW)
    assert prompt is not None
    assert prompt.hook_count == 3
    assert prompt.selected_option == 1
    assert prompt.trust_option == 2
    assert prompt.continue_option == 3
    assert "Approve trusts the listed hooks" in prompt.message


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
    client = _Client(_Response({"action": action}))
    terminal = _Terminal(_HOOK_REVIEW)
    prompt = parse_codex_hook_review_prompt(_HOOK_REVIEW)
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


async def test_verdict_does_not_send_keys_after_terminal_prompt_changes() -> None:
    client = _Client(_Response({"action": "accept"}))
    terminal = _Terminal("Codex is ready")
    prompt = parse_codex_hook_review_prompt(_HOOK_REVIEW)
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
    terminal = _Terminal("Codex is ready" if stale else _HOOK_REVIEW)
    prompt = parse_codex_hook_review_prompt(_HOOK_REVIEW)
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
    assert delivered is not stale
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


async def test_supervisor_clears_card_after_terminal_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.harnesses.codex_native.permissions as permissions

    terminal = _Terminal(_HOOK_REVIEW, "Codex is ready")
    client = _Client(_Response({}, content=b""))
    sleeps = 0
    real_sleep = asyncio.sleep

    async def stop_after_resolution(_delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        await real_sleep(0)
        if sleeps == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(permissions.asyncio, "sleep", stop_after_resolution)
    with pytest.raises(asyncio.CancelledError):
        await permissions.supervise_codex_hook_review_mirror(
            client=client,  # type: ignore[arg-type]
            session_id="conv_test",
            terminal=terminal,  # type: ignore[arg-type]
            poll_interval_s=0,
        )

    assert [url for url, _ in client.posts] == [
        "/v1/sessions/conv_test/hooks/native-permission-request",
        "/v1/sessions/conv_test/events",
    ]
    assert client.posts[-1][1]["type"] == "external_elicitation_resolved"
