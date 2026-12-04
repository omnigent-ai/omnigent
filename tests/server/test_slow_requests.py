"""A request over the threshold is logged once per route and window, quietly otherwise."""

from __future__ import annotations

import re

import httpx
import pytest

from omnigent.db.utils import StatementTally
from omnigent.server.slow_requests import (
    SLOW_REQUEST_ENV,
    SlowRequestLog,
    slow_request_threshold_s,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _slow_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Slow request")]


def test_a_slow_request_is_logged_with_its_route_status_and_load(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = SlowRequestLog(5.0, clock=_Clock())
    with caplog.at_level("WARNING", logger="omnigent.server.slow_requests"):
        assert not log.observe("GET", "/v1/sessions/{session_id}", 4.9, 200, in_flight=3)
        assert log.observe("PATCH", "/v1/sessions/{session_id}", 12.3, 200, in_flight=41)

    assert _slow_lines(caplog) == [
        "Slow request: PATCH /v1/sessions/{session_id} took 12.3 s (status 200, 41 in flight)"
    ]


def test_a_slow_request_shows_how_much_of_it_was_sql(caplog: pytest.LogCaptureFixture) -> None:
    tally = StatementTally()
    for _ in range(16):
        tally.add(0.35)
    log = SlowRequestLog(5.0, clock=_Clock())
    with caplog.at_level("WARNING", logger="omnigent.server.slow_requests"):
        route = "/v1/sessions/{session_id}/events"
        assert log.observe("POST", route, 6.7, 202, in_flight=5, statements=tally)

    assert _slow_lines(caplog) == [
        "Slow request: POST /v1/sessions/{session_id}/events took 6.7 s "
        "(status 202, 5 in flight, 16 SQL statements taking 5.6 s)"
    ]


@pytest.fixture()
def every_request_is_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report every request; the app reads the threshold when it is built."""
    monkeypatch.setenv(SLOW_REQUEST_ENV, "0.000001")


async def test_the_server_counts_the_sql_a_request_ran(
    every_request_is_slow: None, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    # Requested first, so the app below is built with the tiny threshold.
    with caplog.at_level("WARNING", logger="omnigent.server.slow_requests"):
        response = await client.get("/v1/sessions")
    assert response.status_code == 200
    line = next(line for line in _slow_lines(caplog) if "GET /v1/sessions " in line)
    counted = re.search(r", (\d+) SQL statements taking [\d.]+ s\)", line)
    assert counted is not None and int(counted.group(1)) > 0, line


def test_each_route_reports_at_most_once_a_minute_and_counts_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _Clock()
    log = SlowRequestLog(5.0, clock=clock)
    route = "/v1/sessions/{session_id}/events"
    with caplog.at_level("WARNING", logger="omnigent.server.slow_requests"):
        assert log.observe("POST", route, 11.0, 202, in_flight=5)
        clock.now += 10
        assert not log.observe("POST", route, 12.0, 202, in_flight=5)
        assert not log.observe("POST", route, 13.0, None, in_flight=5)
        # Another route has its own window.
        assert log.observe("GET", route, 6.0, 200, in_flight=5)
        clock.now += 60
        assert log.observe("POST", route, 7.0, 202, in_flight=2)

    assert _slow_lines(caplog)[-1] == (
        "Slow request: POST /v1/sessions/{session_id}/events took 7.0 s "
        "(status 202, 2 in flight); 2 more over 5 s since the last report"
    )


@pytest.mark.parametrize(
    "route",
    [
        "/v1/sessions/{session_id}/policies/evaluate",
        "/v1/sessions/{session_id}/hooks/permission-request",
        "/v1/sessions/{session_id}/hooks/native-permission-request",
        "/v1/sessions/{session_id}/hooks/cursor-permission-request",
        "/v1/sessions/{session_id}/hooks/codex-elicitation-request",
        "/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
        "/v1/sessions/{session_id}/hooks/pi-extension-ui",
    ],
)
def test_a_request_waiting_for_a_person_is_not_slow(route: str) -> None:
    log = SlowRequestLog(5.0, clock=_Clock())
    assert not log.observe("POST", route, 300.0, 200, in_flight=1)


def test_a_hook_that_does_not_wait_for_a_person_is_still_reported() -> None:
    log = SlowRequestLog(5.0, clock=_Clock())
    assert log.observe("POST", "/v1/sessions/{session_id}/hooks/route-turn", 9.0, 200, in_flight=1)


@pytest.mark.parametrize(("raw", "expected"), [(None, 5.0), ("2.5", 2.5), ("0", 0.0), ("x", 5.0)])
def test_the_threshold_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
) -> None:
    if raw is None:
        monkeypatch.delenv("OMNIGENT_SLOW_REQUEST_LOG_S", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_SLOW_REQUEST_LOG_S", raw)
    assert slow_request_threshold_s() == expected
    assert not SlowRequestLog(0.0).observe("GET", "/v1/info", 99.0, 200, in_flight=0)
