"""The Claude forwarder stops for a deleted session and backs off failed model posts."""

from __future__ import annotations

import json

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder

_EVENTS_URL = "http://test/v1/sessions/conv_abc/events"


def _response(status: int, body: object, *, url: str = _EVENTS_URL) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("POST", url))


def _not_found(message: str = "Conversation not found") -> httpx.Response:
    return _response(404, {"error": {"code": "not_found", "message": message}})


@pytest.mark.asyncio
async def test_a_session_is_gone_once_not_found_answers_persist() -> None:
    """One 404 isn't enough; "not found" answers spanning the confirm window are."""
    now = [100.0]
    watch = forwarder._SessionGoneWatch(clock=lambda: now[0])

    await watch.on_response(_not_found())
    assert not watch.is_gone("conv_abc")
    now[0] += forwarder._SESSION_GONE_CONFIRM_S
    await watch.on_response(_not_found("Session not found"))
    assert watch.is_gone("conv_abc")
    assert not watch.is_gone("conv_other")


@pytest.mark.asyncio
async def test_an_accepted_post_resets_the_not_found_streak() -> None:
    """A post the server accepts between two 404s means the session is still there."""
    now = [100.0]
    watch = forwarder._SessionGoneWatch(clock=lambda: now[0])

    await watch.on_response(_not_found())
    now[0] += 0.5
    await watch.on_response(_response(202, {}))
    now[0] += forwarder._SESSION_GONE_CONFIRM_S
    await watch.on_response(_not_found())
    assert not watch.is_gone("conv_abc")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        # A 404 about something else the event names.
        _response(404, {"error": {"code": "not_found", "message": "Item not found"}}),
        _response(404, {"detail": "Not Found"}),
        # Not an event post.
        _response(
            404,
            {"error": {"code": "not_found", "message": "Session not found"}},
            url="http://test/v1/sessions/conv_abc",
        ),
    ],
)
async def test_other_404s_never_mark_a_session_gone(response: httpx.Response) -> None:
    now = [100.0]
    watch = forwarder._SessionGoneWatch(clock=lambda: now[0])
    for _ in range(3):
        await watch.on_response(response)
        now[0] += forwarder._SESSION_GONE_CONFIRM_S
    assert not watch.is_gone("conv_abc")


@pytest.mark.asyncio
async def test_a_rejected_model_change_is_dropped_after_three_attempts() -> None:
    """A permanent 4xx is given up like a transcript item, not re-posted every poll."""
    posts: list[str] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content)["data"]["model"])
        return httpx.Response(400, json={"error": {"code": "invalid_input", "message": "no"}})

    dedupe = forwarder._ForwardDedupeState()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handle), base_url="http://test"
    ) as client:
        for _ in range(6):
            await forwarder._post_model_change_if_new(
                client, session_id="conv_abc", dedupe=dedupe, model="claude-opus-4-8"
            )
            dedupe.model_retry_at = 0.0  # each poll comes after the backoff

    assert posts == ["claude-opus-4-8"] * forwarder._HTTP_POST_MAX_PERMANENT_FAILURES
    assert dedupe.posted_model == "claude-opus-4-8"


@pytest.mark.asyncio
async def test_a_failing_model_change_backs_off_between_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each transient failure waits longer before the change is posted again."""
    monkeypatch.setattr("omnigent.util.http_retry.random.random", lambda: 1.0)
    now = [100.0]
    monkeypatch.setattr(forwarder, "_model_retry_clock", lambda: now[0])
    statuses = iter([503, 503, 503, 202])
    posts = 0

    def _handle(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        return httpx.Response(next(statuses), json={})

    dedupe = forwarder._ForwardDedupeState()
    waits: list[float] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handle), base_url="http://test"
    ) as client:

        async def _poll() -> None:
            await forwarder._post_model_change_if_new(
                client, session_id="conv_abc", dedupe=dedupe, model="claude-opus-4-8"
            )

        for _ in range(3):
            await _poll()
            waits.append(dedupe.model_retry_at - now[0])
            now[0] += waits[-1] - 0.01
            await _poll()  # still backing off: no post
            now[0] += 0.01
        await _poll()

    assert posts == 4
    assert waits == [1.0, 2.0, 4.0]
    assert dedupe.posted_model == "claude-opus-4-8"
    assert dedupe.model_failures == 0


@pytest.mark.asyncio
async def test_a_new_model_gets_its_own_retry_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rejections of one model don't use up the next model's attempts or backoff."""
    now = [100.0]
    monkeypatch.setattr(forwarder, "_model_retry_clock", lambda: now[0])
    posts: list[str] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["data"]["model"]
        posts.append(model)
        if model == "model-a" or posts.count(model) == 1:
            return httpx.Response(400, json={"error": {"code": "invalid_input", "message": "no"}})
        return httpx.Response(202, json={})

    dedupe = forwarder._ForwardDedupeState()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handle), base_url="http://test"
    ) as client:
        # Model A is rejected twice; model B's first rejection doesn't exhaust its budget.
        for model in ("model-a", "model-a", "model-b", None):
            await forwarder._post_model_change_if_new(
                client, session_id="conv_abc", dedupe=dedupe, model=model
            )
            now[0] += 60.0

    assert posts == ["model-a", "model-a", "model-b", "model-b"]
    assert dedupe.posted_model == "model-b"
