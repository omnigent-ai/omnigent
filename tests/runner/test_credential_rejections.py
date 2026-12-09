"""A runner stops once every server call has failed on its credentials for the window."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from omnigent.runner import _entry, credential_rejections
from omnigent.runner.credential_rejections import (
    CREDENTIAL_REJECTION_WINDOW_S,
    CallOutcome,
    CredentialRejections,
    classify_response,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _watched(
    *, connection: list[int | None] | None = None
) -> tuple[CredentialRejections, _Clock, list[str]]:
    clock = _Clock()
    tracker = CredentialRejections(clock=clock)
    fired: list[str] = []
    state = connection if connection is not None else [1]
    tracker.watch(on_rejected=lambda: fired.append("rejected"), tunnel_connection=lambda: state[0])
    return tracker, clock, fired


@pytest.mark.parametrize("failure", [CallOutcome.REFUSED, CallOutcome.NO_TOKEN])
def test_fires_once_after_three_failures_spanning_the_window(failure: CallOutcome) -> None:
    tracker, clock, fired = _watched()
    tracker.record(failure)
    clock.now += CREDENTIAL_REJECTION_WINDOW_S - 1
    tracker.record(failure)
    tracker.record(failure)
    assert fired == []
    clock.now += 1
    tracker.record(failure)
    tracker.record(failure)
    assert fired == ["rejected"]


def test_needs_three_failures_even_after_the_window() -> None:
    tracker, clock, fired = _watched()
    tracker.record(CallOutcome.REFUSED)
    clock.now += CREDENTIAL_REJECTION_WINDOW_S * 10
    tracker.record(CallOutcome.REFUSED)
    assert fired == []
    tracker.record(CallOutcome.REFUSED)
    assert fired == ["rejected"]


def test_an_accepted_call_restarts_the_window() -> None:
    tracker, clock, fired = _watched()
    tracker.record(CallOutcome.REFUSED)
    tracker.record(CallOutcome.REFUSED)
    clock.now += CREDENTIAL_REJECTION_WINDOW_S
    tracker.record(CallOutcome.ACCEPTED)
    tracker.record(CallOutcome.REFUSED)
    tracker.record(CallOutcome.REFUSED)
    tracker.record(CallOutcome.REFUSED)
    assert fired == []
    clock.now += CREDENTIAL_REJECTION_WINDOW_S
    tracker.record(CallOutcome.REFUSED)
    assert fired == ["rejected"]


def test_a_forbidden_call_neither_counts_nor_restarts() -> None:
    tracker, clock, fired = _watched()
    tracker.record(CallOutcome.REFUSED)
    for _ in range(5):
        tracker.record(CallOutcome.INCONCLUSIVE)
    clock.now += CREDENTIAL_REJECTION_WINDOW_S
    tracker.record(CallOutcome.REFUSED)
    assert fired == []
    tracker.record(CallOutcome.REFUSED)
    assert fired == ["rejected"]


def test_failures_are_ignored_while_the_tunnel_is_disconnected() -> None:
    connection: list[int | None] = [None]
    tracker, clock, fired = _watched(connection=connection)
    for outcome in [CallOutcome.NO_TOKEN, CallOutcome.REFUSED] * 3:
        tracker.record(outcome)
        clock.now += CREDENTIAL_REJECTION_WINDOW_S
    assert fired == []
    connection[0] = 1
    tracker.record(CallOutcome.NO_TOKEN)
    clock.now += CREDENTIAL_REJECTION_WINDOW_S
    tracker.record(CallOutcome.REFUSED)
    tracker.record(CallOutcome.NO_TOKEN)
    assert fired == ["rejected"]


def test_a_reconnect_restarts_the_window() -> None:
    connection: list[int | None] = [1]
    tracker, clock, fired = _watched(connection=connection)
    tracker.record(CallOutcome.NO_TOKEN)
    tracker.record(CallOutcome.NO_TOKEN)
    connection[0] = None
    clock.now += CREDENTIAL_REJECTION_WINDOW_S * 2
    connection[0] = 2
    tracker.record(CallOutcome.REFUSED)
    assert fired == []
    tracker.record(CallOutcome.REFUSED)
    clock.now += CREDENTIAL_REJECTION_WINDOW_S
    tracker.record(CallOutcome.REFUSED)
    assert fired == ["rejected"]


def test_unwatched_tracker_does_not_fire() -> None:
    tracker, clock, fired = _watched()
    tracker.unwatch()
    for _ in range(3):
        tracker.record(CallOutcome.REFUSED)
        clock.now += CREDENTIAL_REJECTION_WINDOW_S
    assert fired == []


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/oidc/oauth2/v2.0/authorize", CallOutcome.REFUSED),
        ("/.auth/callback?code=abc", CallOutcome.REFUSED),
        ("/v1/sessions/s", CallOutcome.ACCEPTED),
    ],
)
def test_only_login_redirects_count_as_refused(location: str, expected: CallOutcome) -> None:
    assert classify_response(httpx.Response(302, headers={"location": location})) is expected


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[CallOutcome]:
    """Outcomes the runner auth reports, in call order."""
    monkeypatch.setattr("omnigent.cli_auth.databricks_request_headers", lambda *a, **k: {})
    outcomes: list[CallOutcome] = []
    monkeypatch.setattr(
        credential_rejections, "tracker", type("_Recorder", (), {"record": outcomes.append})()
    )
    return outcomes


class _RecoverableDeclineFactory:
    """A mint that declined on a 5xx and mints again once the decline is reset."""

    def __init__(self, token_after_reset: str | None) -> None:
        self.declined = True
        self.declined_by_server_error = True
        self._token_after_reset = token_after_reset

    def __call__(self) -> str | None:
        return None if self.declined else self._token_after_reset

    def call_with_declined(self) -> tuple[str | None, bool]:
        return self(), self.declined

    def reset_decline(self) -> None:
        self.declined = False


class _DefinitiveDeclineFactory:
    declined = True

    def __call__(self) -> str | None:
        return None


def _tokens(*tokens: str | None) -> Callable[[], str | None]:
    remaining = iter(tokens)
    return lambda: next(remaining)


def _raising_factory() -> str | None:
    raise RuntimeError("mint failed")


@pytest.mark.parametrize(
    ("factory", "statuses", "expected"),
    [
        pytest.param(lambda: _tokens("live"), [200], CallOutcome.ACCEPTED, id="accepted"),
        pytest.param(
            lambda: _tokens("expired", "renewed"),
            [401, 200],
            CallOutcome.ACCEPTED,
            id="refreshed",
        ),
        pytest.param(
            lambda: _tokens("expired", "renewed"),
            [401, 401],
            CallOutcome.REFUSED,
            id="refreshed-but-refused",
        ),
        pytest.param(
            lambda: _tokens("expired", None), [401], CallOutcome.REFUSED, id="refused-no-refresh"
        ),
        pytest.param(
            lambda: _tokens("expired", None),
            [403],
            CallOutcome.NO_TOKEN,
            id="forbidden-no-refresh",
        ),
        pytest.param(
            lambda: _tokens("expired", "renewed"),
            [403, 403],
            CallOutcome.INCONCLUSIVE,
            id="forbidden-after-refresh",
        ),
        pytest.param(
            _DefinitiveDeclineFactory, [200], CallOutcome.ACCEPTED, id="declined-bare-accepted"
        ),
        pytest.param(
            _DefinitiveDeclineFactory, [401], CallOutcome.REFUSED, id="declined-bare-refused"
        ),
        pytest.param(
            lambda: _RecoverableDeclineFactory("renewed"),
            [401, 200],
            CallOutcome.ACCEPTED,
            id="declined-remint-accepted",
        ),
        pytest.param(
            lambda: _RecoverableDeclineFactory(None),
            [401],
            CallOutcome.REFUSED,
            id="declined-remint-empty",
        ),
    ],
)
def test_runner_auth_records_each_call_outcome(
    recorded: list[CallOutcome],
    factory: Callable[[], Callable[[], str | None]],
    statuses: list[int],
    expected: CallOutcome,
) -> None:
    responses = iter(statuses)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(responses))

    with httpx.Client(
        auth=_entry._RunnerDatabricksAuth(factory()), transport=httpx.MockTransport(respond)
    ) as client:
        client.post("https://example.invalid/v1/sessions/s/events")
    assert next(responses, None) is None
    assert recorded == [expected]


@pytest.mark.parametrize(
    ("factory", "error"),
    [
        pytest.param(lambda: _tokens(None), httpx.RequestError, id="no-token"),
        pytest.param(lambda: _raising_factory, RuntimeError, id="mint-raises"),
    ],
)
def test_runner_auth_records_a_failed_mint_as_no_token(
    recorded: list[CallOutcome],
    factory: Callable[[], Callable[[], str | None]],
    error: type[Exception],
) -> None:
    with (
        httpx.Client(
            auth=_entry._RunnerDatabricksAuth(factory()),
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        ) as client,
        pytest.raises(error),
    ):
        client.post("https://example.invalid/v1/sessions/s/events")
    assert recorded == [CallOutcome.NO_TOKEN]


def test_runner_auth_does_not_record_a_transport_failure(recorded: list[CallOutcome]) -> None:

    def refuse_connection(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with (
        httpx.Client(
            auth=_entry._RunnerDatabricksAuth(_tokens("live")),
            transport=httpx.MockTransport(refuse_connection),
        ) as client,
        pytest.raises(httpx.ConnectError),
    ):
        client.post("https://example.invalid/v1/sessions/s/events")
    assert recorded == []


async def test_runner_closes_its_tunnel_and_exits_once_credentials_stay_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failures while disconnected do not count; refusals while connected stop the runner."""
    from types import SimpleNamespace

    from fastapi import FastAPI

    from omnigent.runner.transports.ws_tunnel import serve as serve_module
    from omnigent.runner.transports.ws_tunnel.frames import (
        RUNNER_CREDENTIALS_REJECTED_CLOSE_REASON,
    )

    clock = _Clock()
    monkeypatch.setattr(credential_rejections, "tracker", CredentialRejections(clock=clock))
    close_reasons: list[str | None] = []

    def record_spanning_the_window(outcome: CallOutcome) -> None:
        for _ in range(3):
            credential_rejections.tracker.record(outcome)
            clock.now += CREDENTIAL_REJECTION_WINDOW_S

    async def fake_serve_tunnel(_app: object, **kwargs: Any) -> None:
        shutdown_event: asyncio.Event = kwargs["shutdown_event"]
        await asyncio.to_thread(record_spanning_the_window, CallOutcome.REFUSED)
        await asyncio.sleep(0.05)
        assert not shutdown_event.is_set()
        kwargs["event_dispatcher"].connected(lambda _frame: asyncio.sleep(0))
        await asyncio.to_thread(record_spanning_the_window, CallOutcome.REFUSED)
        await asyncio.wait_for(shutdown_event.wait(), timeout=5.0)
        close_reasons.append(kwargs["shutdown_close_reason"]())

    monkeypatch.setattr(serve_module, "serve_tunnel", fake_serve_tunnel)
    monkeypatch.setattr(_entry, "_server_url_from_env", lambda: "https://omnigent.example.com")
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(_entry, "_runner_tunnel_binding_token_from_env", lambda: None)
    monkeypatch.setattr(_entry, "_runner_parent_pid_from_env", lambda: None)
    monkeypatch.setattr(_entry, "_load_runner_idle_timeout_s_from_config", lambda: 0)
    monkeypatch.setattr(_entry, "_install_signal_handlers", lambda *_a, **_k: None)
    monkeypatch.setattr(_entry, "_runner_auth_factory", None)
    monkeypatch.setattr(_entry, "gc", SimpleNamespace(freeze=lambda: None))
    monkeypatch.setattr(_entry, "create_app", lambda **_kwargs: FastAPI())
    monkeypatch.setattr("omnigent.runner.identity.get_stable_runner_id", lambda: "runner-test-id")
    loop = asyncio.get_running_loop()
    try:
        with pytest.raises(_entry.RunnerTunnelAuthRejectedError, match="login"):
            await _entry._run_tunnel_from_env()
    finally:
        loop.set_exception_handler(None)
    assert close_reasons == [RUNNER_CREDENTIALS_REJECTED_CLOSE_REASON]
