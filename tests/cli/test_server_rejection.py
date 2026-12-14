"""Tests for classifying the server's rate-limit and administrator-ban rejections."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import click
import httpx
import pytest
from omnigent_client._errors import OmnigentError, RateLimitedError

from omnigent import server_rejection as server_rejection_module
from omnigent.server_rejection import (
    BAN_DETAIL,
    BANNED_EXIT_CODE,
    RATE_LIMIT_RETRY_BUDGET_S,
    RATE_LIMITED_EXIT_CODE,
    RateLimitRetryingClient,
    ServerRejection,
    ServerRejectionError,
    rejection_of,
    send_waiting_out_rate_limits,
    server_rejection,
    transient_server_error,
    transport_failure_of,
)
from omnigent.util import http_retry


def _response(status: int, body: object, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status, json=body, headers=headers, request=httpx.Request("GET", "http://s/v1/x")
    )


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            _response(429, {"error": {"code": "rate_limited"}}, {"retry-after": "7"}),
            ServerRejection(banned=False, message="Rate limited by the server; retry in 7 s."),
        ),
        (
            _response(429, {"error_code": "REQUEST_LIMIT_EXCEEDED"}),
            ServerRejection(banned=False, message="Rate limited by the server; retry shortly."),
        ),
        (_response(403, {"detail": BAN_DETAIL}), ServerRejection(banned=True, message=BAN_DETAIL)),
        (
            _response(403, {"error": {"code": "user_blocked", "message": BAN_DETAIL}}),
            ServerRejection(banned=True, message=BAN_DETAIL),
        ),
        (_response(403, {"detail": "Not your session."}), None),
        (_response(401, {"detail": BAN_DETAIL}), None),
        (_response(503, {"detail": "unavailable"}), None),
    ],
    ids=["429-hint", "429-no-hint", "ban-detail", "ban-code", "plain-403", "401", "503"],
)
def test_server_rejection_classifies_rate_limits_and_the_ban(
    response: httpx.Response, expected: ServerRejection | None
) -> None:
    """Only a 429 and the administrator-ban 403 are rejections; other errors are not.

    :param response: The server's response.
    :param expected: The classification it should get.
    :returns: None.
    """
    assert server_rejection(response) == expected


def test_rejections_map_to_distinct_exit_codes() -> None:
    """Scripts can tell a rate limit (retry later) from a ban (stop).

    :returns: None.
    """
    assert ServerRejection(banned=False, message="").exit_code == RATE_LIMITED_EXIT_CODE == 75
    assert ServerRejection(banned=True, message="").exit_code == BANNED_EXIT_CODE == 77


def test_rejection_of_follows_the_cause_chain_and_sdk_errors() -> None:
    """A rejection is found behind wrapped HTTP errors and the SDK's typed errors.

    :returns: None.
    """
    status_error = httpx.HTTPStatusError(
        "429", request=httpx.Request("GET", "http://s"), response=_response(429, {})
    )
    try:
        try:
            raise status_error
        except httpx.HTTPStatusError as exc:
            raise click.ClickException("Could not read the session.") from exc
    except click.ClickException as wrapped:
        assert rejection_of(wrapped) == server_rejection(status_error.response)

    banned = ServerRejection(banned=True, message=BAN_DETAIL)
    assert rejection_of(ServerRejectionError(banned)) == banned
    assert rejection_of(RateLimitedError("slow down", 429, "")) == ServerRejection(
        banned=False, message="Rate limited by the server; retry shortly."
    )
    assert rejection_of(OmnigentError(str({"detail": BAN_DETAIL}), 403, "")) == banned
    assert rejection_of(OmnigentError("forbidden", 403, "")) is None
    assert rejection_of(click.ClickException("No server configured.")) is None


@pytest.mark.parametrize("status", [502, 503, 504])
def test_rejection_of_reports_a_gateway_or_availability_status_as_transient(status: int) -> None:
    """A 502, 503 or 504 left to ``main()`` is a transient failure, not a crash.

    :param status: The server's status.
    :returns: None.
    """
    response = _response(status, {"detail": "unavailable"}, {"retry-after": "5"})
    error = httpx.HTTPStatusError(str(status), request=response.request, response=response)
    expected = ServerRejection(
        banned=False, message=f"Server unavailable ({status}); retry in 5 s."
    )

    assert transient_server_error(response) == expected
    assert rejection_of(error) == expected
    assert rejection_of(OmnigentError("unavailable", status, "")) == ServerRejection(
        banned=False, message=f"Server unavailable ({status}); retry shortly."
    )
    assert expected.exit_code == RATE_LIMITED_EXIT_CODE


@pytest.mark.parametrize(
    "error",
    [
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        httpx.ReadError("[Errno 104] Connection reset by peer"),
        httpx.ConnectError("[Errno 111] Connection refused"),
        httpx.ReadTimeout(""),
    ],
    ids=["disconnected", "reset", "refused", "read-timeout"],
)
def test_rejection_of_reports_a_failed_connection_as_transient(error: httpx.HTTPError) -> None:
    """A dropped, refused or timed-out connection, even wrapped, says to retry.

    :param error: The transport failure.
    :returns: None.
    """
    wrapped = click.ClickException("Could not read the session.")
    wrapped.__cause__ = error

    rejection = transport_failure_of(wrapped)

    assert rejection is not None
    assert not rejection.banned
    assert rejection.message.startswith(f"Couldn't reach the server ({type(error).__name__}")
    assert rejection.message.endswith("retry shortly.")
    # A command's own ClickException for the failure keeps its exit code in main().
    assert rejection_of(wrapped) is None


@pytest.mark.parametrize("status", [500, 501, 404])
def test_rejection_of_leaves_other_server_errors_alone(status: int) -> None:
    """A 500 may be a bug worth reporting, so it is no transient failure.

    :param status: The server's status.
    :returns: None.
    """
    response = _response(status, {"detail": "boom"})
    error = httpx.HTTPStatusError(str(status), request=response.request, response=response)

    assert transient_server_error(response) is None
    assert rejection_of(error) is None
    assert transport_failure_of(httpx.LocalProtocolError("bad request line")) is None


class _VirtualTime:
    """Stand-in for the ``time`` module: a monotonic clock that sleeping advances."""

    def __init__(self) -> None:
        self.now_s = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now_s += seconds


class _NoJitter:
    """Stand-in for the ``random`` module that always picks the lowest jitter."""

    @staticmethod
    def uniform(low: float, high: float) -> float:
        return low


@pytest.fixture
def virtual_time(monkeypatch: pytest.MonkeyPatch) -> _VirtualTime:
    """Replace the retry pacing's clock and jitter with deterministic stand-ins."""
    clock = _VirtualTime()
    monkeypatch.setattr(server_rejection_module, "time", clock)
    monkeypatch.setattr(http_retry, "random", _NoJitter)
    return clock


class _ScriptedTransport(httpx.BaseTransport):
    """Answers with scripted statuses, then 200, reading each body as a network transport does.

    Unlike ``httpx.MockTransport`` it never calls ``request.read()``, so a streamed body
    stays streamed.
    """

    def __init__(self, statuses: list[tuple[int, dict[str, str]]]) -> None:
        self.statuses = statuses
        self.bodies: list[bytes] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(b"".join(request.stream))  # type: ignore[arg-type]
        status, headers = self.statuses.pop(0) if self.statuses else (200, {})
        return httpx.Response(status, headers=headers, json={"detail": BAN_DETAIL})


def _scripted_client(
    *statuses: tuple[int, dict[str, str]],
) -> tuple[RateLimitRetryingClient, list[bytes]]:
    """A retrying client whose server answers with *statuses* in order, then 200.

    :returns: The client, and the body of each request the server received.
    """
    transport = _ScriptedTransport(list(statuses))
    return RateLimitRetryingClient(transport=transport, base_url="http://s"), transport.bodies


@pytest.mark.parametrize(
    ("method", "body"),
    [("GET", None), ("POST", {"json": {"text": "hi"}}), ("POST", {"files": {"f": b"bundle"}})],
    ids=["read", "write", "upload"],
)
def test_rate_limited_request_is_resent_until_it_succeeds(
    virtual_time: _VirtualTime,
    capsys: pytest.CaptureFixture[str],
    method: str,
    body: dict[str, object] | None,
) -> None:
    """A 429 is waited out and the same request re-sent, writes and uploads included.

    Each wait is the larger of the hint and a backoff that doubles per 429, and each
    one is announced on stderr.

    :param virtual_time: The pacing's deterministic clock.
    :param capsys: Pytest output capture.
    :param method: HTTP method of the request.
    :param body: The request's body arguments, if any.
    :returns: None.
    """
    client, sent = _scripted_client((429, {"retry-after": "1"}), (429, {}))
    with client:
        response = client.request(method, "/v1/x", **(body or {}))  # type: ignore[arg-type]

    assert response.status_code == 200
    assert virtual_time.sleeps == [1.0, 2.0]
    assert len(sent) == 3
    assert len(set(sent)) == 1
    assert capsys.readouterr().err.splitlines() == [
        "Rate limited by the server; retrying in 1 s.",
        "Rate limited by the server; retrying in 2 s.",
    ]


def test_rate_limit_retries_stop_before_the_budget_runs_out(virtual_time: _VirtualTime) -> None:
    """A limit that outlasts the budget returns its last 429 once the next wait can't fit.

    :param virtual_time: The pacing's deterministic clock.
    :returns: None.
    """
    client, sent = _scripted_client(*[(429, {"retry-after": "3"})] * 20)
    with client:
        response = client.get("/v1/x")

    assert response.status_code == 429
    assert virtual_time.sleeps == [3.0, 3.0, 4.0, 8.0, 16.0]
    assert sum(virtual_time.sleeps) <= RATE_LIMIT_RETRY_BUDGET_S
    assert len(sent) == 6


@pytest.mark.parametrize(
    "status",
    [(429, {"retry-after": "120"}), (403, {}), (401, {}), (503, {"retry-after": "1"})],
    ids=["hint-past-budget", "ban", "unauthorized", "unavailable"],
)
def test_other_answers_are_returned_without_a_resend(
    virtual_time: _VirtualTime, status: tuple[int, dict[str, str]]
) -> None:
    """A hint past the budget, the ban and other errors come back after one request.

    :param virtual_time: The pacing's deterministic clock.
    :param status: The server's one answer.
    :returns: None.
    """
    client, sent = _scripted_client(status)
    with client:
        response = client.get("/v1/x")

    assert response.status_code == status[0]
    assert (len(sent), virtual_time.sleeps) == (1, [])


def test_streamed_body_is_not_resent(virtual_time: _VirtualTime) -> None:
    """A body streamed from an iterator can't be sent twice, so its 429 comes back as is.

    :param virtual_time: The pacing's deterministic clock.
    :returns: None.
    """

    def _chunks() -> Iterator[bytes]:
        yield b"chunk"

    client, sent = _scripted_client((429, {"retry-after": "1"}))
    with client:
        response = client.post("/v1/x", content=_chunks())

    assert response.status_code == 429
    assert (len(sent), virtual_time.sleeps) == (1, [])


def test_a_set_stop_returns_the_429_without_waiting_or_resending(
    virtual_time: _VirtualTime,
) -> None:
    """A 429 that comes back after the stop was set is returned at once, unannounced.

    :param virtual_time: The pacing's deterministic clock.
    :returns: None.
    """
    stop = threading.Event()
    sent: list[int] = []

    def send() -> httpx.Response:
        sent.append(1)
        stop.set()  # e.g. the user pressed Ctrl-C while this request was in flight
        return httpx.Response(429, headers={"retry-after": "1"})

    response = send_waiting_out_rate_limits(send, stop=stop)

    assert (response.status_code, len(sent), virtual_time.sleeps) == (429, 1, [])


def test_setting_the_stop_ends_a_wait_without_a_resend() -> None:
    """A stop set mid-wait ends the wait at once and returns the last 429, unsent again.

    :returns: None.
    """
    stop = threading.Event()
    sent: list[int] = []

    def send() -> httpx.Response:
        sent.append(1)
        return httpx.Response(429, headers={"retry-after": "30"})

    threading.Timer(0.2, stop.set).start()
    started = time.monotonic()
    response = send_waiting_out_rate_limits(send, stop=stop)

    assert (response.status_code, len(sent)) == (429, 1)
    assert time.monotonic() - started < 5


def test_cli_help_documents_the_rejection_exit_codes() -> None:
    """``omnigent --help`` names both exit codes so scripts can act on them.

    :returns: None.
    """
    from click.testing import CliRunner

    from omnigent.cli import cli

    result = CliRunner().invoke(cli, ["--help"])

    assert result.exit_code == 0, result.output
    assert f"{RATE_LIMITED_EXIT_CODE}  Rate limited for longer than" in result.output
    assert f"{BANNED_EXIT_CODE}  An administrator has disabled execution" in result.output


@pytest.mark.parametrize("on", [True, False], ids=["feature-on", "feature-off"])
def test_a_read_rides_out_a_gateway_error_only_with_the_feature(
    virtual_time: _VirtualTime,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    on: bool,
) -> None:
    if on:
        monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    else:
        monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    client, bodies = _scripted_client((502, {}), (503, {}))

    response = client.get("/v1/sessions/s1")

    assert (response.status_code, len(bodies)) == ((200, 3) if on else (502, 1))
    err = capsys.readouterr().err
    assert err.count("Server temporarily unavailable (") == (2 if on else 0)


def test_with_the_feature_an_unkeyed_write_is_not_resent_after_a_gateway_error(
    virtual_time: _VirtualTime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    client, bodies = _scripted_client((502, {}))

    response = client.post("/v1/sessions/s1/events", json={"text": "hi"})

    assert (response.status_code, len(bodies)) == (502, 1)


def test_with_the_feature_a_reset_lookup_is_sent_again(
    virtual_time: _VirtualTime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    sent: list[int] = []

    def send() -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            raise httpx.RemoteProtocolError("Server disconnected")
        return httpx.Response(200)

    response = send_waiting_out_rate_limits(send, method="GET")

    assert (response.status_code, len(sent)) == (200, 2)


def test_with_the_feature_a_redirected_write_is_not_resent_after_a_connect_failure(
    virtual_time: _VirtualTime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The POST was taken before the redirect; a failed redirected GET says nothing else.
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(1)
            return httpx.Response(303, headers={"location": "/v1/read"})
        raise httpx.ConnectError("refused", request=request)

    client = RateLimitRetryingClient(
        transport=httpx.MockTransport(handler), base_url="http://s", follow_redirects=True
    )
    with client, pytest.raises(httpx.ConnectError):
        client.post("/v1/write", json={"text": "hi"})

    assert (len(posts), virtual_time.sleeps) == (1, [])
