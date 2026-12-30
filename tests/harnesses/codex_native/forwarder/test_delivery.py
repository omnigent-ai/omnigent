"""Delivery tests for Codex forwarder."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.inner.databricks_executor import DatabricksAuthError
from omnigent.util import http_retry
from tests.harnesses.codex_native.forwarder._support import (
    _RaisingPostClient,
    _RecordingClient,
    _usage_event,
)


@pytest.mark.asyncio
async def test_post_session_event_dead_letters_durable_event_on_permanent_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A permanently-failed durable event is dead-lettered to disk (#1120).

    Drives ``_post_session_event`` (the health-tracking wrapper) with a stubbed
    inner that returns an HTTP 500, and asserts the dropped
    ``external_conversation_item`` payload is appended to
    ``{bridge_dir}/dead_letter.jsonl``.

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    import json as _json

    fwd._reset_forward_health()

    async def _failing_inner(client, session_id, *, event_type, data, max_attempts, timeout):
        return fwd._PostResult(
            response=httpx.Response(500, request=httpx.Request("POST", "http://test"))
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _failing_inner)
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        data = {"item_type": "message", "item_data": {"role": "assistant"}}
        await fwd._post_session_event(
            MagicMock(),
            "conv_codex1",
            event_type="external_conversation_item",
            data=data,
        )
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    dl_path = tmp_path / "dead_letter.jsonl"
    lines = dl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = _json.loads(lines[0])
    assert record["session_id"] == "conv_codex1"
    assert record["event_type"] == "external_conversation_item"
    assert record["payload"] == data


@pytest.mark.asyncio
async def test_post_session_event_does_not_dead_letter_ephemeral_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An ephemeral (non-durable) event is NOT dead-lettered on failure (#1120).

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    fwd._reset_forward_health()

    async def _failing_inner(client, session_id, *, event_type, data, max_attempts, timeout):
        return fwd._PostResult(
            response=httpx.Response(500, request=httpx.Request("POST", "http://test"))
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _failing_inner)
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        await fwd._post_session_event(
            MagicMock(),
            "conv_codex1",
            event_type="external_output_text_delta",
            data={"delta": "hi"},
        )
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    assert not (tmp_path / "dead_letter.jsonl").exists()


@pytest.mark.asyncio
async def test_post_session_event_dead_letters_usage_on_permanent_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A permanently-failed ``external_session_usage`` event is dead-lettered (#1120).

    Usage is the other durable type alongside conversation items, so its
    transcript/usage data must also be recoverable on a sustained outage.

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    import json as _json

    fwd._reset_forward_health()

    async def _failing_inner(client, session_id, *, event_type, data, max_attempts, timeout):
        return fwd._PostResult(
            response=httpx.Response(500, request=httpx.Request("POST", "http://test"))
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _failing_inner)
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        data = {"context_tokens": 1234, "model": "databricks-claude-opus-4-7"}
        await fwd._post_session_event(
            MagicMock(),
            "conv_codex_usage",
            event_type="external_session_usage",
            data=data,
        )
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    dl_path = tmp_path / "dead_letter.jsonl"
    lines = dl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = _json.loads(lines[0])
    assert record["session_id"] == "conv_codex_usage"
    assert record["event_type"] == "external_session_usage"
    assert record["payload"] == data


class _SequencedPostClient:
    """Return or raise configured POST outcomes in order."""

    def __init__(self, outcomes: list[httpx.Response | Exception]) -> None:
        self._outcomes = outcomes
        self.calls: list[tuple[str, object, float | None]] = []

    async def post(
        self,
        url: str,
        *,
        json: object,
        timeout: float | None = None,
    ) -> httpx.Response:
        self.calls.append((url, json, timeout))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_transport", [False, True], ids=["credential-lookup", "lost-reply"])
async def test_durable_item_waits_for_credential_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    prior_transport: bool,
) -> None:
    """Keep the exact idempotent item owned until a credential lookup recovers."""
    data = {"item_type": "message", "source_id": "thread:turn:item"}
    request = httpx.Request("POST", "https://example.test/events")
    response = httpx.Response(200, request=request)
    outcomes: list[httpx.Response | Exception] = []
    if prior_transport:
        outcomes.append(httpx.ReadTimeout("response lost", request=request))
    outcomes.extend([DatabricksAuthError("private credential provider detail"), response])
    client = _SequencedPostClient(outcomes)
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    fwd._reset_forward_health()
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        result = await fwd._post_session_event(
            client,  # type: ignore[arg-type]
            "conv_recovery",
            event_type="external_conversation_item",
            data=data,
            max_attempts=None,
        )
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    assert result is response
    assert len(client.calls) == 2 + int(prior_transport)
    assert all(
        body == {"type": "external_conversation_item", "data": data}
        for _url, body, _timeout in client.calls
    )
    assert not (tmp_path / "dead_letter.jsonl").exists()
    assert "private credential provider detail" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "data", "durable", "replayable", "prior_transport"),
    [
        (
            "external_conversation_item",
            {"item_type": "message", "source_id": "thread:turn:item"},
            True,
            True,
            False,
        ),
        (
            "external_conversation_item",
            {"item_type": "message", "source_id": "thread:turn:item"},
            True,
            True,
            True,
        ),
        ("external_conversation_item", {"item_type": "message"}, True, False, False),
        ("external_session_usage", {"context_tokens": 1234}, True, False, False),
        ("external_output_text_delta", {"delta": "preview"}, False, False, False),
        ("external_session_status", {"status": "idle"}, False, False, False),
    ],
)
async def test_auth_failure_preserves_durable_events_for_safe_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    data: dict,
    durable: bool,
    replayable: bool,
    prior_transport: bool,
) -> None:
    """Credential failure retains durable data; only idempotent items replay."""
    failure = DatabricksAuthError("private credential service detail")
    outcomes: list[httpx.Response | Exception] = []
    if prior_transport:
        outcomes.append(
            httpx.ReadTimeout("response lost", request=httpx.Request("POST", "http://test"))
        )
    outcomes.append(failure)
    client = _SequencedPostClient(outcomes)
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    fwd._reset_forward_health()
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        with pytest.raises(DatabricksAuthError) as caught:
            await fwd._post_session_event(
                client,  # type: ignore[arg-type]
                "conv_auth",
                event_type=event_type,
                data=data,
                max_attempts=1 + int(prior_transport),
            )
        assert caught.value is failure
        assert len(client.calls) == 1 + int(prior_transport)
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    dead_letter = tmp_path / "dead_letter.jsonl"
    if durable:
        record = json.loads(dead_letter.read_text())
        assert record["payload"] == data
        assert record["session_id"] == "conv_auth"
        assert record["event_type"] == event_type
        assert record["delivered_ambiguous"] is True
        assert record["transport_error"] == "DatabricksAuthError"
        assert record["http_status"] is None
        assert "private credential" not in dead_letter.read_text()
    else:
        assert not dead_letter.exists()

    recovered_client = _RecordingClient()
    await fwd._replay_dead_letters_before_resume(recovered_client, tmp_path)  # type: ignore[arg-type]
    await fwd._replay_dead_letters_before_resume(recovered_client, tmp_path)  # type: ignore[arg-type]
    assert recovered_client.posts == (
        [("/v1/sessions/conv_auth/events", {"type": event_type, "data": data})]
        if replayable
        else []
    )
    assert dead_letter.exists() is (durable and not replayable)


@pytest.mark.asyncio
async def test_post_session_event_inner_classifies_ambiguous_skip() -> None:
    """
    An ambiguous conversation-item transport failure surfaces as ambiguous (#1579).

    The inner used to conflate this with a proven-undelivered failure (both
    returned ``None``); replay must be able to tell them apart.
    """
    client = _RaisingPostClient(
        httpx.ReadTimeout("response lost", request=httpx.Request("POST", "http://test"))
    )
    result = await fwd._post_session_event_inner(
        client,
        "conv_codex1",
        event_type="external_conversation_item",
        data={"item_type": "message"},
    )
    assert result.response is None
    assert result.delivered_ambiguous is True
    assert result.transport_error == "ReadTimeout"
    # Ambiguous items are abandoned immediately — no retries.
    assert client.calls == 1


@pytest.mark.asyncio
async def test_idempotent_conversation_item_retries_ambiguous_failure_until_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stable source id makes response-loss retries duplicate-safe."""
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    request = httpx.Request("POST", "http://test")
    client = _SequencedPostClient(
        [
            httpx.ReadTimeout("response lost", request=request),
            httpx.Response(503, request=request),
            httpx.ConnectError("connection refused", request=request),
            *[httpx.ReadTimeout("response lost", request=request) for _ in range(4)],
            httpx.Response(202, request=request),
        ]
    )
    data = {
        "item_type": "message",
        "item_data": {"role": "assistant"},
        "source_id": "thread_1:turn_1:item_1",
    }

    result = await fwd._post_session_event_inner(
        client,  # type: ignore[arg-type]
        "conv_codex1",
        event_type="external_conversation_item",
        data=data,
        max_attempts=None,
        timeout=5.0,
    )

    assert result.response is not None
    assert result.response.status_code == 202
    assert [call[1] for call in client.calls] == [
        {"type": "external_conversation_item", "data": data},
    ] * 8
    assert [call[2] for call in client.calls] == [5.0, 10.0, 10.0, 10.0, 20.0, 40.0, 60.0, 60.0]


class _SlowServerPostClient:
    """Answer only POST attempts whose deadline outlasts the server's latency."""

    def __init__(self, latency_seconds: float) -> None:
        self._latency_seconds = latency_seconds
        self.timeouts: list[float | None] = []

    async def post(
        self,
        url: str,
        *,
        json: object,
        timeout: float | None = None,
    ) -> httpx.Response:
        self.timeouts.append(timeout)
        request = httpx.Request("POST", f"http://test{url}")
        if timeout is not None and timeout < self._latency_seconds:
            if len(self.timeouts) >= 20:
                pytest.fail(f"item never acknowledged; attempt deadlines: {self.timeouts}")
            raise httpx.ReadTimeout("response not received", request=request)
        return httpx.Response(202, request=request)


@pytest.mark.asyncio
async def test_idempotent_conversation_item_is_acknowledged_by_a_slow_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each timed-out attempt extends the next deadline so a slow server can answer."""
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    client = _SlowServerPostClient(latency_seconds=55.0)

    posted = await fwd._post_external_item(
        client,  # type: ignore[arg-type]
        "conv_x",
        item_type="function_call_output",
        item_data={"call_id": "call_1", "output": "commit abc123"},
        response_id="codex_turn_1",
        source_id="thread_1:turn_1:item_1",
    )

    assert posted is True
    assert client.timeouts == [5.0, 10.0, 20.0, 40.0, 60.0]


@pytest.mark.asyncio
async def test_idempotent_conversation_item_bounds_long_source_id() -> None:
    """Long native ids are hashed into the server's source-id limit."""
    client = _RecordingClient()

    posted = await fwd._post_external_item(
        client,  # type: ignore[arg-type]
        "conv_x",
        item_type="message",
        item_data={"role": "assistant", "content": []},
        response_id="codex_turn_1",
        source_id="source:" + ("x" * 300),
    )

    assert posted is True
    source_id = client.posts[0][1]["data"]["source_id"]
    assert isinstance(source_id, str)
    assert source_id.startswith("codex:")
    assert len(source_id) <= 256


@pytest.mark.asyncio
async def test_idempotent_conversation_items_keep_order_while_older_post_is_slow() -> None:
    """Concurrent resume/live delivery cannot let a newer item overtake an older one."""

    class _BlockingFirstPostClient(_RecordingClient):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def post(
            self,
            url: str,
            *,
            json: dict,
            timeout: float | None = None,
        ) -> httpx.Response:
            if not self.posts:
                self.entered.set()
                await self.release.wait()
            return await super().post(url, json=json, timeout=timeout)

    client = _BlockingFirstPostClient()
    token = fwd._conversation_item_locks.set({})
    try:
        older = asyncio.create_task(
            fwd._post_external_item(
                client,  # type: ignore[arg-type]
                "conv_x",
                item_type="message",
                item_data={"role": "assistant", "content": []},
                response_id="codex_turn_1",
                source_id="thread_1:turn_1:item_1",
            )
        )
        await asyncio.wait_for(client.entered.wait(), timeout=5.0)
        newer = asyncio.create_task(
            fwd._post_external_item(
                client,  # type: ignore[arg-type]
                "conv_x",
                item_type="message",
                item_data={"role": "assistant", "content": []},
                response_id="codex_turn_2",
                source_id="thread_1:turn_2:item_2",
            )
        )
        await asyncio.sleep(0)
        assert client.posts == []

        client.release.set()
        assert await asyncio.gather(older, newer) == [True, True]
    finally:
        fwd._conversation_item_locks.reset(token)

    assert [body["data"]["source_id"] for _url, body in client.posts] == [
        "thread_1:turn_1:item_1",
        "thread_1:turn_2:item_2",
    ]


@pytest.mark.asyncio
async def test_cancelled_idempotent_item_is_dead_lettered_for_safe_replay(tmp_path: Path) -> None:
    """Shutdown during an in-flight completion keeps a replayable disk record."""

    class _BlockingPostClient:
        def __init__(self) -> None:
            self.entered = asyncio.Event()

        async def post(
            self,
            url: str,
            *,
            json: dict,
            timeout: float | None = None,
        ) -> httpx.Response:
            self.entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    client = _BlockingPostClient()
    dead_letter_token = fwd._dead_letter_dir.set(tmp_path)
    locks_token = fwd._conversation_item_locks.set({})
    try:
        task = asyncio.create_task(
            fwd._post_external_item(
                client,  # type: ignore[arg-type]
                "conv_x",
                item_type="message",
                item_data={"role": "assistant", "content": []},
                response_id="codex_turn_1",
                source_id="thread_1:turn_1:item_1",
            )
        )
        await asyncio.wait_for(client.entered.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        fwd._conversation_item_locks.reset(locks_token)
        fwd._dead_letter_dir.reset(dead_letter_token)

    import json as _json

    record = _json.loads((tmp_path / "dead_letter.jsonl").read_text().splitlines()[0])
    assert record["delivered_ambiguous"] is True
    assert record["payload"]["source_id"] == "thread_1:turn_1:item_1"


@pytest.mark.asyncio
async def test_post_session_event_inner_classifies_proven_undelivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A connect failure exhausted after retries is proven-undelivered, not ambiguous.
    """
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    client = _RaisingPostClient(
        httpx.ConnectError("refused", request=httpx.Request("POST", "http://test"))
    )
    result = await fwd._post_session_event_inner(
        client,
        "conv_codex1",
        event_type="external_conversation_item",
        data={"item_type": "message"},
    )
    assert result.response is None
    assert result.delivered_ambiguous is False
    assert result.transport_error == "ConnectError"
    # Connect failures are safe to retry, so all attempts are spent.
    assert client.calls == fwd._POST_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_post_session_event_dead_letters_ambiguous_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An ambiguous-skip drop is dead-lettered with ``delivered_ambiguous=True`` (#1579).

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    import json as _json

    fwd._reset_forward_health()

    async def _ambiguous_inner(client, session_id, *, event_type, data, max_attempts, timeout):
        return fwd._PostResult(
            response=None, delivered_ambiguous=True, transport_error="ReadTimeout"
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _ambiguous_inner)
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        await fwd._post_session_event(
            MagicMock(),
            "conv_codex1",
            event_type="external_conversation_item",
            data={"item_type": "message"},
        )
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    record = _json.loads((tmp_path / "dead_letter.jsonl").read_text().splitlines()[0])
    assert record["delivered_ambiguous"] is True
    assert record["http_status"] is None
    assert record["transport_error"] == "ReadTimeout"


@pytest.mark.asyncio
async def test_post_session_event_dead_letters_records_http_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A status-bearing failure records ``http_status`` and is not ambiguous (#1579).

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    import json as _json

    fwd._reset_forward_health()

    async def _failing_inner(client, session_id, *, event_type, data, max_attempts, timeout):
        return fwd._PostResult(
            response=httpx.Response(503, request=httpx.Request("POST", "http://test"))
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _failing_inner)
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        await fwd._post_session_event(
            MagicMock(),
            "conv_codex1",
            event_type="external_conversation_item",
            data={"item_type": "message"},
        )
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    record = _json.loads((tmp_path / "dead_letter.jsonl").read_text().splitlines()[0])
    assert record["http_status"] == 503
    assert record["delivered_ambiguous"] is False
    assert record["transport_error"] is None


@pytest.mark.asyncio
async def test_replay_dead_letters_before_resume_reposts_proven_undelivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Before resume, a proven-undelivered record is re-POSTed and removed (#1579).

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    fwd.append_dead_letter(
        tmp_path,
        session_id="conv_codex1",
        event_type="external_conversation_item",
        payload={"item_type": "message"},
        reason="proven-undelivered transport failure after retries",
        delivered_ambiguous=False,
        http_status=None,
        transport_error="ConnectError",
    )

    posted: list[dict] = []

    async def _ok_inner(client, session_id, *, event_type, data, max_attempts, timeout):
        posted.append(
            {
                "session_id": session_id,
                "event_type": event_type,
                "data": data,
                "max_attempts": max_attempts,
                "timeout": timeout,
            }
        )
        return fwd._PostResult(
            response=httpx.Response(200, request=httpx.Request("POST", "http://test"))
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _ok_inner)
    await fwd._replay_dead_letters_before_resume(MagicMock(), tmp_path)

    assert len(posted) == 1
    assert posted[0]["session_id"] == "conv_codex1"
    assert posted[0]["event_type"] == "external_conversation_item"
    assert posted[0]["data"] == {"item_type": "message"}
    # Replay re-POSTs with a single attempt and a short timeout so a large file
    # or a hung server cannot stall startup.
    assert posted[0]["max_attempts"] == 1
    assert posted[0]["timeout"] == fwd._REPLAY_POST_TIMEOUT_SECONDS
    # Delivered → record removed.
    assert not (tmp_path / "dead_letter.jsonl").exists()


@pytest.mark.asyncio
async def test_replay_dead_letters_before_resume_skips_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Before resume, an ambiguous record is never re-POSTed and is retained (#1579).

    :param tmp_path: Pytest temp dir standing in for the bridge dir.
    :param monkeypatch: Pytest patcher (auto-restores the stubbed inner).
    """
    fwd.append_dead_letter(
        tmp_path,
        session_id="conv_codex1",
        event_type="external_conversation_item",
        payload={"item_type": "message"},
        reason="ambiguous transport failure (may already be committed)",
        delivered_ambiguous=True,
    )

    called = False

    async def _inner(client, session_id, *, event_type, data, **_kwargs):
        nonlocal called
        called = True
        return fwd._PostResult(
            response=httpx.Response(200, request=httpx.Request("POST", "http://test"))
        )

    monkeypatch.setattr(fwd, "_post_session_event_inner", _inner)
    await fwd._replay_dead_letters_before_resume(MagicMock(), tmp_path)

    assert called is False
    # Ambiguous record retained as a forensic record.
    assert (tmp_path / "dead_letter.jsonl").exists()


class _RecordingPostClient:
    """Async client stub that records each ``post`` call's kwargs."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self.calls: list[dict] = []

    async def post(self, url: str, **kwargs: object) -> httpx.Response:
        self.calls.append(kwargs)
        return self._response


@pytest.mark.asyncio
async def test_post_session_event_inner_single_attempt_and_timeout() -> None:
    """
    ``max_attempts=1`` makes one POST (no retry) and ``timeout`` is threaded through.

    Replay relies on both so a hung server fails fast and startup is bounded (#1579).
    """
    client = _RecordingPostClient(
        httpx.Response(503, request=httpx.Request("POST", "http://test"))
    )
    result = await fwd._post_session_event_inner(
        client,
        "conv_codex1",
        event_type="external_conversation_item",
        data={"item_type": "message"},
        max_attempts=1,
        timeout=5.0,
    )
    # A single attempt even though 503 is normally retryable.
    assert len(client.calls) == 1
    assert client.calls[0]["timeout"] == 5.0
    assert result.response is not None
    assert result.response.status_code == 503


async def test_post_session_event_records_connectivity_failure_for_watchdog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex's exhausted-retry POST failure is recorded for the idle watchdog.

    Writer half of issue #1119 for the codex forwarder: when every attempt to
    POST a session event raises a connect error, ``_post_session_event`` must
    record the failure in ``_native_forwarder_health`` (via
    ``_log_post_transport_failure``) so the harness idle-turn watchdog can name
    the connectivity cause instead of a generic "wedged LLM" reason.
    """
    from omnigent.native import _native_forwarder_health as health

    class _AlwaysConnectError:
        """Stub client whose every POST fails to connect."""

        async def post(self, url: str, *, json: object) -> httpx.Response:
            """Raise a connect error mimicking an unreachable server."""
            del json
            raise httpx.ConnectError("No route to host", request=httpx.Request("POST", url))

    async def _no_sleep(_seconds: float) -> None:
        """No-op sleep so the retry loop doesn't add real delay."""

    monkeypatch.setattr(fwd, "_sleep", _no_sleep)

    health.clear()
    try:
        result = await fwd._post_session_event(
            _AlwaysConnectError(),  # type: ignore[arg-type]
            "conv_x",
            event_type="external_session_status",
            data={},
        )
        assert result is None
        detail = health.recent_post_failure(60.0)
        assert detail is not None
        assert "external_session_status" in detail
        assert "No route to host" in detail
    finally:
        health.clear()


def test_post_retry_delay_waits_for_retry_after_and_spreads_out() -> None:
    """A 429's Retry-After sets the wait; every wait is jittered so sessions don't sync."""
    limited = httpx.Response(429, headers={"Retry-After": "6"})
    waits = [fwd._post_retry_delay(1, limited) for _ in range(20)]
    assert all(6.0 <= wait_s <= 7.2 for wait_s in waits)
    assert len(set(waits)) > 1
    backoff = [fwd._post_retry_delay(3) for _ in range(20)]
    assert all(0.2 <= wait_s <= 0.4 for wait_s in backoff)
    assert len(set(backoff)) > 1
    # A short hint is a floor: the eighth attempt still waits half to all of 12.8 s.
    short_hint = httpx.Response(429, headers={"Retry-After": "1"})
    assert all(6.4 <= fwd._post_retry_delay(8, short_hint) <= 12.8 for _ in range(20))


def _rate_limited_client(
    monkeypatch: pytest.MonkeyPatch, statuses: list[int], headers: dict[str, str] | None = None
) -> tuple[httpx.AsyncClient, list[str], list[float]]:
    """Return a client answering *statuses* in order, the posted event types, and the sleeps.

    Sleeps advance the rate-limit gate's clock instead of waiting, and jitter is pinned so
    each wait equals its backoff step.
    """
    monkeypatch.setattr(http_retry.random, "random", lambda: 1.0)
    now = [100.0]
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    slept: list[float] = []
    posted: list[str] = []
    replies = iter(statuses)

    async def _advance(delay: float) -> None:
        slept.append(round(delay, 3))
        now[0] += delay

    def _handle(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content)["type"])
        return httpx.Response(next(replies), headers=headers, json={})

    monkeypatch.setattr(fwd, "_sleep", _advance)
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handle), base_url="http://test")
    return client, posted, slept


@pytest.mark.asyncio
async def test_a_rate_limit_is_one_backoff_for_every_post_on_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 holds back the client's next post too, whose own 429 keeps doubling the wait."""
    client, posted, slept = _rate_limited_client(monkeypatch, [429, 429, 202])
    async with client:
        delta = await fwd._post_session_event_inner(
            client, "conv_x", event_type="external_output_text_delta", data={}, max_attempts=1
        )
        # A one-shot post isn't sent while the gate is closed.
        skipped = await fwd._post_session_event_inner(
            client, "conv_x", event_type="external_output_text_delta", data={}, max_attempts=1
        )
        status = await fwd._post_session_event_inner(
            client, "conv_x", event_type="external_session_status", data={"status": "running"}
        )

    assert delta.response is not None and delta.response.status_code == 429
    assert skipped.response is None
    assert status.response is not None and status.response.status_code == 202
    assert posted == [
        "external_output_text_delta",
        "external_session_status",
        "external_session_status",
    ]
    assert slept == [1.0, 2.0]


@pytest.mark.asyncio
async def test_a_bounded_event_outlasts_its_attempts_while_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429s don't use up a status event's three attempts, so a rate limit can't drop it."""
    client, posted, slept = _rate_limited_client(monkeypatch, [429, 429, 429, 429, 202])
    async with client:
        result = await fwd._post_session_event_inner(
            client, "conv_x", event_type="external_session_status", data={"status": "running"}
        )

    assert result.response is not None and result.response.status_code == 202
    assert len(posted) == 5
    assert slept == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.asyncio
async def test_a_post_waits_again_when_another_post_extends_the_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post sleeping at the gate re-checks it, so a 429 that lands meanwhile holds it too."""
    client, posted, slept = _rate_limited_client(monkeypatch, [202])
    now = [100.0]
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    gate = fwd._rate_limit_gate(client)
    gate.record_rate_limit(httpx.Response(429))  # closed until 101

    async def _advance(delay: float) -> None:
        slept.append(round(delay, 3))
        if len(slept) == 1:
            # Halfway through the wait, another post on this client gets a 429.
            now[0] += 0.5
            gate.record_rate_limit(httpx.Response(429))  # now closed until 102.5
            delay -= 0.5
        now[0] += delay

    monkeypatch.setattr(fwd, "_sleep", _advance)
    async with client:
        result = await fwd._post_session_event_inner(
            client, "conv_x", event_type="external_session_status", data={"status": "idle"}
        )

    assert result.response is not None and result.response.status_code == 202
    assert slept == [1.0, 1.5]
    assert posted == ["external_session_status"]


@pytest.mark.asyncio
async def test_a_shutting_down_forwarder_does_not_wait_out_a_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The final usage flush gives up under a sustained 429 and leaves the usage for replay."""
    client, posted, slept = _rate_limited_client(
        monkeypatch, [429] * 10, headers={"Retry-After": "120"}
    )
    coalescer = fwd._SessionUsageCoalescer(client, "conv_x", model="gpt-5.5")
    coalescer.record(_usage_event("thread_123", (10, 0, 5), (10, 0, 5))["params"])
    fwd._mark_closing(client)
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        async with client:
            await asyncio.wait_for(coalescer.close(), timeout=5)
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    assert posted == ["external_session_usage"]
    # Not even the server's 120 s hint holds up shutdown.
    assert slept == []
    dead_letters = (tmp_path / "dead_letter.jsonl").read_text().splitlines()
    assert [json.loads(line)["event_type"] for line in dead_letters] == ["external_session_usage"]


@pytest.mark.asyncio
async def test_shutdown_wakes_a_post_already_waiting_out_a_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A usage flush waiting at the gate when shutdown begins leaves the usage for replay."""
    client, posted, _slept = _rate_limited_client(
        monkeypatch, [429] * 10, headers={"Retry-After": "120"}
    )
    waiting = asyncio.Event()

    async def _wait_until_cancelled(delay: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(fwd, "_sleep", _wait_until_cancelled)
    coalescer = fwd._SessionUsageCoalescer(client, "conv_x", model="gpt-5.5")
    coalescer.record(_usage_event("thread_123", (10, 0, 5), (10, 0, 5))["params"])
    token = fwd._dead_letter_dir.set(tmp_path)
    try:
        async with client:
            flush = asyncio.create_task(coalescer.close())
            await asyncio.wait_for(waiting.wait(), timeout=5)
            fwd._mark_closing(client)
            await asyncio.wait_for(flush, timeout=5)
    finally:
        fwd._dead_letter_dir.reset(token)
        fwd._reset_forward_health()

    assert posted == ["external_session_usage"]
    dead_letters = (tmp_path / "dead_letter.jsonl").read_text().splitlines()
    assert [json.loads(line)["event_type"] for line in dead_letters] == ["external_session_usage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "failed"])
async def test_post_status_retries_terminal_edge_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """Terminal idle/failed edges survive brief 5xx outages instead of dropping after 3 tries."""
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    request = httpx.Request("POST", "http://test")
    client = _SequencedPostClient(
        [
            httpx.Response(502, request=request),
            httpx.Response(502, request=request),
            httpx.Response(502, request=request),
            httpx.Response(502, request=request),
            httpx.Response(202, request=request),
        ]
    )

    try:
        posted = await fwd._post_status(
            client,  # type: ignore[arg-type]
            "conv_codex1",
            status,
            response_id="codex_turn_1",
        )
    finally:
        fwd._reset_forward_health()

    assert posted is True
    assert len(client.calls) == 5
    assert [call[1]["data"]["status"] for call in client.calls] == [status] * 5


@pytest.mark.asyncio
async def test_post_status_keeps_running_edge_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient running edges stay bounded to _POST_MAX_ATTEMPTS."""
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    request = httpx.Request("POST", "http://test")
    client = _SequencedPostClient([httpx.Response(502, request=request) for _ in range(5)])

    try:
        posted = await fwd._post_status(
            client,  # type: ignore[arg-type]
            "conv_codex1",
            "running",
            response_id="codex_turn_1",
        )
    finally:
        fwd._reset_forward_health()

    assert posted is False
    assert len(client.calls) == fwd._POST_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_post_status_does_not_retry_permanent_400_on_terminal_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent 4xx rejections stop immediately even for terminal edges."""
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    request = httpx.Request("POST", "http://test")
    client = _SequencedPostClient(
        [
            httpx.Response(400, request=request),
            httpx.Response(202, request=request),
        ]
    )

    try:
        posted = await fwd._post_status(
            client,  # type: ignore[arg-type]
            "conv_codex1",
            "idle",
            response_id="codex_turn_1",
        )
    finally:
        fwd._reset_forward_health()

    assert posted is False
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "failed"])
async def test_post_status_propagates_auth_error_on_terminal_edge(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """Credential-lookup failures propagate immediately on terminal status edges."""
    monkeypatch.setattr(fwd, "_sleep", AsyncMock())
    failure = DatabricksAuthError("credentials unavailable")
    calls = 0

    class _AuthFailingClient:
        async def post(self, url: str, json: dict[str, object]) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise failure

    try:
        with pytest.raises(DatabricksAuthError) as caught:
            await fwd._post_status(
                _AuthFailingClient(),  # type: ignore[arg-type]
                "conv_codex1",
                status,
                response_id="codex_turn_1",
            )
    finally:
        fwd._reset_forward_health()

    assert caught.value is failure
    assert calls == 1
