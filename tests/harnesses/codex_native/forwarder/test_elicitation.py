"""Elicitation tests for Codex forwarder."""

from __future__ import annotations

import asyncio
from copy import deepcopy

import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as fwd


class _FlakyElicitationClient:
    """
    Elicitation client stub: configurable failures, then HTTP 200.

    Real stub (not MagicMock) so unexpected extra calls surface in
    :attr:`posts`. Each call records ``(url, json)``. The first
    ``transport_failures`` calls raise ``httpx.ReadError`` (a severed
    long-poll) and the next ``gateway_failures`` calls return HTTP 502
    (a proxy gateway error); every later call returns 200 with a
    JSON-RPC result body.

    :param transport_failures: Calls to fail with ``httpx.ReadError``
        before succeeding, e.g. ``1``.
    :param gateway_failures: Calls to answer with HTTP 502 after the
        transport failures, e.g. ``0``.
    """

    def __init__(self, transport_failures: int = 0, gateway_failures: int = 0) -> None:
        self.posts: list[tuple[str, dict]] = []
        self._transport_failures = transport_failures
        self._gateway_failures = gateway_failures

    async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
        """
        Record the call and fail/succeed per the configured schedule.

        :param url: Request URL, e.g.
            ``"/v1/sessions/conv_x/hooks/codex-elicitation-request"``.
        :param json: Codex JSON-RPC request envelope.
        :param timeout: Per-attempt budget (ignored by the stub).
        :returns: HTTP 502 during the gateway-failure window, else 200
            with a JSON-RPC result body.
        :raises httpx.ReadError: During the transport-failure window.
        """
        self.posts.append((url, deepcopy(json)))
        attempt = len(self.posts)
        if attempt <= self._transport_failures:
            raise httpx.ReadError(
                "proxy severed the long-poll",
                request=httpx.Request("POST", url),
            )
        if attempt <= self._transport_failures + self._gateway_failures:
            return httpx.Response(502, request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"action": "accept", "content": {}, "_meta": None},
            request=httpx.Request("POST", url),
        )


async def _instant_retry_sleep(_seconds: float) -> None:
    """
    Drop-in for ``_elicitation_retry_sleep`` that returns at once.

    :param _seconds: Ignored backoff duration.
    :returns: None.
    """
    return


_ELICITATION_EVENT: dict = {
    "id": 7,
    "method": "mcpServer/elicitation/request",
    "params": {"mode": "form", "message": "Pick a date"},
}


@pytest.mark.asyncio
async def test_elicitation_post_reposts_after_transport_cut_with_same_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A severed elicitation long-poll is re-POSTed with the identical envelope.

    This is the invisible-stuck bug for codex sub-agents: one transport
    error used to abandon the prompt to the native-TUI path nobody is
    watching. The envelope must be byte-identical on the retry — the
    server derives the deterministic elicitation id from (session,
    method, rpc id), so an identical re-POST re-parks the SAME prompt
    and keeps the approval card alive.
    """
    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _instant_retry_sleep)
    client = _FlakyElicitationClient(transport_failures=1)

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]  # stub implements the one used method
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is not None
    assert response.status_code == 200
    # 2 = one severed attempt + one successful retry. 1 means the
    # transport error abandoned the prompt (the production bug).
    assert len(client.posts) == 2, f"expected 2 attempts, got {len(client.posts)}"
    # Identical (url, envelope) on the retry is the re-park contract.
    assert client.posts[0] == client.posts[1]
    assert client.posts[0][0] == "/v1/sessions/conv_x/hooks/codex-elicitation-request"


@pytest.mark.asyncio
@pytest.mark.parametrize("sever_headers", [{}, {"Retry-After": "60"}], ids=["bare", "hinted"])
async def test_elicitation_post_resets_backoff_after_a_gateway_severed_poll(
    monkeypatch: pytest.MonkeyPatch,
    sever_headers: dict[str, str],
) -> None:
    """
    A gateway-severed HELD poll resets the retry backoff; fast failures grow it.

    The front door caps a request at 300s and answers with 504, so a parked
    approval is severed every five minutes. A backoff that kept doubling
    pushed the re-POST past the server's re-park grace, which cleared the
    approval card to "Resolved elsewhere" between polls. Growth belongs to
    fast failures (a sick or unreachable server), not to a poll the gateway
    held for its full budget.
    """
    loop = asyncio.get_running_loop()
    clock = {"t": 0.0}
    monkeypatch.setattr(loop, "time", lambda: clock["t"])
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        """
        Record the backoff instead of waiting it out.

        :param seconds: Backoff the loop asked for.
        :returns: None.
        """
        sleeps.append(seconds)

    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _record_sleep)
    held = fwd._CODEX_ELICITATION_HELD_POLL_FLOOR_SECONDS + 290.0
    # (held_s, outcome) per attempt: a gateway sever holds the poll for its
    # full budget, a refused connection fails instantly.
    script = [
        (held, "5xx"),
        (held, "5xx"),
        (0.0, "cut"),
        (0.0, "cut"),
        (held, "5xx"),
        (0.0, "ok"),
    ]

    class _ScriptedElicitationClient:
        """Stub client whose POSTs follow *script*, advancing the fake clock."""

        def __init__(self) -> None:
            self.posts: list[tuple[str, dict]] = []

        async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
            """
            Fail or succeed per the script, charging the attempt's hold time.

            :param url: Request URL.
            :param json: Codex JSON-RPC request envelope.
            :param timeout: Per-attempt budget (ignored by the stub).
            :returns: 504 for a gateway sever, 200 once the script says so.
            :raises httpx.ReadError: For an instantly refused connection.
            """
            del timeout
            self.posts.append((url, json))
            held_s, outcome = script[len(self.posts) - 1]
            clock["t"] += held_s
            request = httpx.Request("POST", url)
            if outcome == "cut":
                raise httpx.ReadError("connection refused", request=request)
            if outcome == "5xx":
                # A severed held poll's Retry-After must not delay the re-park.
                return httpx.Response(504, headers=sever_headers, request=request)
            return httpx.Response(200, json={"action": "accept"}, request=request)

    client = _ScriptedElicitationClient()

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]  # stub implements the one used method
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is not None
    assert response.status_code == 200
    initial = fwd._CODEX_ELICITATION_RETRY_INITIAL_BACKOFF_SECONDS
    assert sleeps == [initial, initial, initial, initial * 2, initial * 4], (
        "a gateway-severed held poll must reset the backoff so the re-POST lands "
        "inside the server's re-park grace; only fast failures may back off"
    )


@pytest.mark.asyncio
async def test_elicitation_post_retries_gateway_5xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 5xx (proxy gateway error on a severed long-poll) is retried.

    The Databricks Apps proxy answers a killed upstream long-poll with
    502/504 rather than a clean transport error; the verdict may still
    be pending server-side, so the forwarder must re-park rather than
    treat it as final.
    """
    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _instant_retry_sleep)
    client = _FlakyElicitationClient(gateway_failures=1)

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is not None
    assert response.status_code == 200
    # 2 = the 502 attempt + the successful retry; 1 would mean 5xx was
    # treated as a final answer and the prompt abandoned.
    assert len(client.posts) == 2


@pytest.mark.asyncio
async def test_elicitation_post_waits_out_a_5xx_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503's ``Retry-After`` is a floor on the re-POST's wait, as a 429's is."""
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        """
        Record the wait instead of sleeping.

        :param seconds: Wait the loop asked for.
        :returns: None.
        """
        sleeps.append(seconds)

    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _record_sleep)

    class _UnavailableOnceClient:
        """Stub client that answers 503 with ``Retry-After: 5``, then 200."""

        def __init__(self) -> None:
            self.posts = 0

        async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
            """
            Refuse the first POST with a hinted 503, accept the next.

            :param url: Request URL.
            :param json: Codex JSON-RPC request envelope (ignored).
            :param timeout: Per-attempt budget (ignored).
            :returns: The scripted response.
            """
            del json, timeout
            self.posts += 1
            request = httpx.Request("POST", url)
            if self.posts == 1:
                return httpx.Response(503, headers={"Retry-After": "5"}, request=request)
            return httpx.Response(200, json={"action": "accept"}, request=request)

    client = _UnavailableOnceClient()

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]  # stub implements the one used method
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is not None and response.status_code == 200
    assert client.posts == 2
    assert len(sleeps) == 1 and 5.0 <= sleeps[0] <= 6.0, sleeps


@pytest.mark.asyncio
async def test_elicitation_post_caps_a_huge_5xx_retry_after_at_the_interactive_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503's ``Retry-After: 3600`` waits at most the 60 s interactive cap, not an hour."""
    sleeps: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        """
        Record the wait instead of sleeping.

        :param seconds: Wait the loop asked for.
        :returns: None.
        """
        sleeps.append(seconds)

    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _record_sleep)

    class _UnavailableOnceClient:
        """Stub client that answers 503 with ``Retry-After: 3600``, then 200."""

        def __init__(self) -> None:
            self.posts = 0

        async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
            """
            Refuse the first POST with a long-hinted 503, accept the next.

            :param url: Request URL.
            :param json: Codex JSON-RPC request envelope (ignored).
            :param timeout: Per-attempt budget (ignored).
            :returns: The scripted response.
            """
            del json, timeout
            self.posts += 1
            request = httpx.Request("POST", url)
            if self.posts == 1:
                return httpx.Response(503, headers={"Retry-After": "3600"}, request=request)
            return httpx.Response(200, json={"action": "accept"}, request=request)

    client = _UnavailableOnceClient()

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]  # stub implements the one used method
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is not None and response.status_code == 200
    cap_s = fwd._CODEX_ELICITATION_MAX_RETRY_AFTER_SECONDS
    assert cap_s == 60.0
    assert len(sleeps) == 1 and cap_s <= sleeps[0] <= cap_s * 1.2, sleeps


@pytest.mark.asyncio
async def test_elicitation_post_gives_up_on_a_5xx_retry_after_past_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fast 503 whose ``Retry-After`` outlasts the budget ends the wait instead of
    re-POSTing early."""
    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _instant_retry_sleep)
    hint_s = int(fwd._CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS) + 60

    class _UnavailableClient:
        """Stub client that answers every POST 503 with a hint past the budget."""

        def __init__(self) -> None:
            self.posts = 0

        async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
            """
            Refuse the POST with a long-hinted 503.

            :param url: Request URL.
            :param json: Codex JSON-RPC request envelope (ignored).
            :param timeout: Per-attempt budget (ignored).
            :returns: The 503 response.
            """
            del json, timeout
            self.posts += 1
            request = httpx.Request("POST", url)
            return httpx.Response(503, headers={"Retry-After": str(hint_s)}, request=request)

    client = _UnavailableClient()

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]  # stub implements the one used method
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is None
    assert client.posts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hint_s", [60, 200_000], ids=["waited", "past-budget"])
async def test_elicitation_post_honors_a_fast_503_hint_after_a_429_wait(
    monkeypatch: pytest.MonkeyPatch,
    hint_s: int,
) -> None:
    """A fast 503 after a long 429 wait is still a fast refusal: its ``Retry-After`` paces
    the re-POST, or ends the wait when it outlasts the budget."""
    from omnigent.util import http_retry

    loop = asyncio.get_running_loop()
    clock = {"t": 0.0}
    monkeypatch.setattr(loop, "time", lambda: clock["t"])
    monkeypatch.setattr(http_retry, "_clock", lambda: clock["t"])
    elicitation_sleeps: list[float] = []

    async def _advance(seconds: float) -> None:
        """
        Advance the fake clock instead of sleeping.

        :param seconds: Wait the 429 helper asked for.
        :returns: None.
        """
        clock["t"] += seconds

    async def _record_sleep(seconds: float) -> None:
        """
        Record the forwarder's own wait and advance the fake clock.

        :param seconds: Wait the loop asked for.
        :returns: None.
        """
        elicitation_sleeps.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(http_retry, "_sleep", _advance)
    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _record_sleep)
    script = [
        httpx.Response(429, headers={"Retry-After": "12"}),
        httpx.Response(503, headers={"Retry-After": str(hint_s)}),
        httpx.Response(200, json={"action": "accept"}),
    ]

    class _ScriptedClient:
        """Stub client answering 429, then a fast hinted 503, then 200."""

        def __init__(self) -> None:
            self.posts = 0

        async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
            """
            Return the next scripted response at once.

            :param url: Request URL.
            :param json: Codex JSON-RPC request envelope (ignored).
            :param timeout: Per-attempt budget (ignored).
            :returns: The scripted response.
            """
            del json, timeout
            self.posts += 1
            response = script[self.posts - 1]
            response.request = httpx.Request("POST", url)
            return response

    client = _ScriptedClient()

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]  # stub implements the one used method
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    if hint_s == 60:
        assert response is not None and response.status_code == 200
        assert client.posts == 3
        assert len(elicitation_sleeps) == 1 and 60.0 <= elicitation_sleeps[0] <= 72.0
    else:
        assert response is None
        assert client.posts == 2
        assert elicitation_sleeps == []


@pytest.mark.asyncio
async def test_elicitation_post_4xx_is_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 4xx is a deliberate server rejection — returned without retry.

    Retrying a rejection would hammer the server with a request it
    already refused; the caller logs it and leaves the native request
    unanswered.
    """

    class _RejectingClient:
        """Client stub answering every elicitation POST with HTTP 400."""

        def __init__(self) -> None:
            self.posts: list[tuple[str, dict]] = []

        async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
            """
            Record the call and reject it.

            :param url: Request URL.
            :param json: Codex JSON-RPC request envelope.
            :param timeout: Per-attempt budget (ignored by the stub).
            :returns: HTTP 400.
            """
            self.posts.append((url, json))
            return httpx.Response(400, request=httpx.Request("POST", url))

    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _instant_retry_sleep)
    client = _RejectingClient()

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is not None
    assert response.status_code == 400
    # 1 = the rejection was final; 2+ means 4xx is being retried.
    assert len(client.posts) == 1


@pytest.mark.asyncio
async def test_elicitation_post_returns_none_when_budget_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An exhausted retry budget returns ``None`` (caller leaves the
    native request unanswered, matching the old single-attempt outcome).
    """
    # Budget smaller than the first backoff → exactly one attempt.
    monkeypatch.setattr(fwd, "_CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _instant_retry_sleep)
    client = _FlakyElicitationClient(transport_failures=100)

    response = await fwd._post_codex_elicitation_request(
        client,  # type: ignore[arg-type]
        "conv_x",
        event=_ELICITATION_EVENT,
    )

    assert response is None
    # 1 = the deadline check stopped the loop before a second attempt
    # (backoff 1.0s > 0.5s budget); more means the budget is ignored.
    assert len(client.posts) == 1


class _RateLimitedElicitationClient:
    """
    Elicitation client stub: ``limited`` HTTP 429s (``Retry-After: 2``), then HTTP 200.

    Each call records ``(url, json)``, so a test sees every re-POST.

    :param limited: Calls to answer with HTTP 429 before succeeding, e.g. ``2``.
    """

    def __init__(self, limited: int) -> None:
        self.posts: list[tuple[str, dict]] = []
        self._limited = limited

    async def post(self, url: str, *, json: dict, timeout: httpx.Timeout) -> httpx.Response:
        """
        Record the call and refuse it while the limit lasts.

        :param url: Request URL, e.g.
            ``"/v1/sessions/conv_x/hooks/codex-elicitation-request"``.
        :param json: Codex JSON-RPC request envelope.
        :param timeout: Per-attempt budget (ignored by the stub).
        :returns: HTTP 429 during the limit, else 200 with an accept decision.
        """
        self.posts.append((url, deepcopy(json)))
        if len(self.posts) <= self._limited:
            return httpx.Response(
                429, headers={"Retry-After": "2"}, request=httpx.Request("POST", url)
            )
        return httpx.Response(200, json={"decision": "accept"}, request=httpx.Request("POST", url))


# Every Codex request the hook shows the user: command and file-change approvals, and
# questions.
_HOOK_METHODS = (
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/tool/requestUserInput",
)


def _hook_event(method: str) -> dict:
    """
    A Codex server-to-client request the hook carries to the user.

    :param method: Codex JSON-RPC method, e.g. ``"item/fileChange/requestApproval"``.
    :returns: The JSON-RPC request envelope.
    """
    return {"id": 9, "method": method, "params": {"threadId": "t1", "turnId": "u1"}}


@pytest.fixture
def rate_limit_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """
    Make the shared rate-limit helper's waits instant, on a clock they advance.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: The waits the helper took, in order.
    """
    from omnigent.util import http_retry

    now = [0.0]
    waits: list[float] = []

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(http_retry, "_sleep", _sleep)
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(fwd, "_elicitation_retry_sleep", _instant_retry_sleep)
    return waits


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _HOOK_METHODS)
async def test_a_rate_limited_hook_request_is_waited_out_and_shown(
    rate_limit_waits: list[float], method: str
) -> None:
    """
    A 429 means the request wasn't taken: it's sent again after the limit, unchanged.

    Before, a 429 was final: a command approval came back to Codex as a decline
    ("rejected by user"), and a file-change approval or question was left unanswered,
    with no card shown.
    """
    client = _RateLimitedElicitationClient(limited=2)

    result = await fwd._codex_elicitation_hook_result(
        client,  # type: ignore[arg-type]
        "conv_x",
        event=_hook_event(method),
    )

    assert result == {"decision": "accept"}
    assert len(client.posts) == 3
    # The same envelope re-parks the same elicitation server-side.
    assert client.posts[0] == client.posts[1] == client.posts[2]
    assert len(rate_limit_waits) == 2
    assert all(wait >= 2.0 for wait in rate_limit_waits), "Retry-After is the floor"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _HOOK_METHODS)
async def test_a_rate_limit_that_outlasts_the_budget_is_not_answered_for_the_user(
    monkeypatch: pytest.MonkeyPatch, rate_limit_waits: list[float], method: str
) -> None:
    """Still limited when the hook's budget runs out: left unanswered, never declined."""
    monkeypatch.setattr(fwd, "_CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS", 5.0)
    client = _RateLimitedElicitationClient(limited=1000)

    result = await fwd._codex_elicitation_hook_result(
        client,  # type: ignore[arg-type]
        "conv_x",
        event=_hook_event(method),
    )

    assert result is None
    assert 1 < len(client.posts) < 10
    assert sum(rate_limit_waits) <= 5.0
