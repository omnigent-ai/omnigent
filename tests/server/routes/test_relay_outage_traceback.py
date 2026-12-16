"""A runner outage logs its traceback once; every relayed session still reports its outcome."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from omnigent.debug_logging import _stamp_error_dimensions, exception_attributes, record_to_row
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_OUTCOME_EVENT = "runner_stream_disconnected"
# The row attributes an exception gives a debug-log row.
_ERROR_KEYS = (
    "exception_type",
    "exception_cause_type",
    "error_category",
    "error_impact",
    "error_phase",
)


class _ClosedTunnel:
    """A stream whose tunnel is already gone, as when the runner process died."""

    async def __aenter__(self) -> Any:
        raise ConnectionError("tunnel closed before request completed")

    async def __aexit__(self, *exc: object) -> None:
        return None


class _OfflineRunnerClient:
    """A runner client whose every stream fails the way a closed tunnel does."""

    def stream(self, method: str, path: str, *, timeout: Any) -> _ClosedTunnel:
        del method, path, timeout
        return _ClosedTunnel()


def _outcomes(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event_name", None) == _OUTCOME_EVENT]


async def _lose_runner(
    store: SqlAlchemyConversationStore, runner_id: str, sessions: int
) -> list[str]:
    """Relay *sessions* sessions through *runner_id* and let its tunnel drop for all of them."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    session_ids = [store.create_conversation(runner_id=runner_id).id for _ in range(sessions)]
    try:
        await asyncio.wait_for(
            asyncio.gather(
                *(
                    orchestration._relay_runner_stream(
                        session_id,
                        _OfflineRunnerClient(),  # type: ignore[arg-type]
                        store,
                        runner_id=runner_id,
                    )
                    for session_id in session_ids
                )
            ),
            timeout=30,
        )
    finally:
        for session_id in session_ids:
            sessions_module._session_status_cache.pop(session_id, None)
            session_stream.close(session_id)
    return session_ids


@pytest.fixture
def short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Wait out a lost runner for 0.3 s, retrying every 20 ms, instead of 90 s.

    As with the real grace, every session loses the runner first and reports the outage
    when its grace runs out, so all of one outage's sessions began it before any report.
    """
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.3)
    monkeypatch.setattr(orchestration, "_RELAY_RETRY_INTERVAL_S", 0.02)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_grace")
async def test_a_runner_outage_logs_one_traceback_and_every_session_its_outcome(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    store = SqlAlchemyConversationStore(db_uri)

    session_ids = await _lose_runner(store, "runner_outage", 5)

    outcomes = _outcomes(caplog)
    assert sorted(r.session_id for r in outcomes) == sorted(session_ids)
    assert [bool(r.exc_info) for r in outcomes].count(True) == 1
    rows = [record_to_row(r, "server") for r in outcomes]
    assert [row["stack_trace"] is not None for row in rows].count(True) == 1
    traced = next(row for row in rows if row["stack_trace"] is not None)
    assert "_RelayTransportLost: runner stream transport lost" in traced["stack_trace"]
    # The rows without a traceback carry the same error attributes as the one with it,
    # and the same attribute names overall.
    errors = [{key: row["attributes"].get(key) for key in _ERROR_KEYS} for row in rows]
    assert errors == [errors[0]] * len(errors)
    assert errors[0]["exception_type"] == "_RelayTransportLost"
    assert errors[0]["exception_cause_type"] == "ConnectionError"
    assert len({frozenset(row["attributes"]) for row in rows}) == 1
    assert {row["level"] for row in rows} == {"WARNING"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_grace")
async def test_each_outage_of_the_same_runner_logs_its_own_traceback(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    store = SqlAlchemyConversationStore(db_uri)

    first = await _lose_runner(store, "runner_flaps", 3)
    second = await _lose_runner(store, "runner_flaps", 3)

    traced = [r.session_id for r in _outcomes(caplog) if bool(r.exc_info)]
    assert len(traced) == 2
    assert traced[0] in first and traced[1] in second


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_grace")
async def test_a_single_session_outage_logs_its_traceback(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    store = SqlAlchemyConversationStore(db_uri)

    [session_id] = await _lose_runner(store, "runner_alone", 1)

    [outcome] = _outcomes(caplog)
    assert outcome.session_id == session_id
    assert outcome.exc_info
    # The traceback's own exception supplies the error attributes, as before.
    assert "exception_type" not in outcome.attributes


class _ReadyThenDroppedStream:
    """A stream that reaches ready on its first heartbeat, then drops: a runner back, then gone."""

    async def __aenter__(self) -> _ReadyThenDroppedStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_text(self) -> AsyncIterator[str]:
        yield 'data: {"type": "session.heartbeat"}\n\n'
        raise ConnectionError("tunnel closed after ready")


class _ScriptedRunnerClient:
    """A runner client whose stream runs each session's script of ``drop``/``ready`` steps."""

    def __init__(self, scripts: dict[str, list[str]]) -> None:
        self._scripts = scripts
        self._calls: dict[str, int] = {}

    def stream(self, method: str, path: str, *, timeout: Any) -> Any:
        del method, timeout
        session_id = path.split("/")[3]  # /v1/sessions/{session_id}/stream
        script = self._scripts[session_id]
        call = self._calls.get(session_id, 0)
        self._calls[session_id] = call + 1
        step = script[min(call, len(script) - 1)]
        return _ReadyThenDroppedStream() if step == "ready" else _ClosedTunnel()


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_grace")
async def test_an_outage_after_a_recovery_logs_its_traceback_past_a_delayed_session(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A session of the first outage that reports late must not suppress the second outage.

    The recovering session loses the runner, reaches ready on its retry, then loses it
    again. The delayed session loses the runner once and reports at its grace's end,
    before the second outage's session does.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    caplog.set_level(logging.INFO)
    store = SqlAlchemyConversationStore(db_uri)
    runner_id = "runner_recovers"
    recovering = store.create_conversation(runner_id=runner_id).id
    delayed = store.create_conversation(runner_id=runner_id).id
    client = _ScriptedRunnerClient({recovering: ["drop", "ready", "drop"], delayed: ["drop"]})
    try:
        await asyncio.wait_for(
            asyncio.gather(
                *(
                    orchestration._relay_runner_stream(
                        session_id,
                        client,  # type: ignore[arg-type]
                        store,
                        runner_id=runner_id,
                    )
                    for session_id in (recovering, delayed)
                )
            ),
            timeout=30,
        )
    finally:
        for session_id in (recovering, delayed):
            sessions_module._session_status_cache.pop(session_id, None)
            session_stream.close(session_id)

    outcomes = _outcomes(caplog)
    assert sorted(r.session_id for r in outcomes) == sorted([recovering, delayed])
    assert sorted(r.session_id for r in outcomes if r.exc_info) == sorted([recovering, delayed])


def test_outage_traceback_record_forgets_runners_after_twice_the_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 90.0)
    due = orchestration._outage_traceback_due

    assert due("runner_a", 0.0, 1, 1.0)
    # Another session of the same outage began before the first report.
    assert not due("runner_a", 0.5, 1, 2.0)
    assert due("runner_b", 100.0, 2, 101.0)
    # A third runner's report, more than twice the grace later, prunes both.
    assert due("runner_c", 300.0, 3, 301.0)
    assert set(orchestration._runner_outage_records) == {"runner_c"}
    # A later outage of a forgotten runner logs its traceback again.
    assert due("runner_a", 302.0, 1, 303.0)
    # Without a runner, an outage start, or a connection era there is nothing to group by.
    assert due(None, 0.0, 1, 304.0)
    assert due("runner_c", None, 3, 304.0)
    assert due("runner_c", 300.0, None, 304.0)
    assert set(orchestration._runner_outage_records) == {"runner_a", "runner_c"}


def test_outage_traceback_record_logs_again_after_a_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 90.0)
    due = orchestration._outage_traceback_due
    epoch = orchestration._runner_outage_epoch

    first_era = epoch("runner_d", 0.0)
    assert due("runner_d", 0.0, first_era, 1.0)
    # A session of the first outage that reports late is still the same era: silent.
    assert not due("runner_d", 0.0, first_era, 2.0)
    # A ready stream of the runner starts a new era; its outage logs anew, and a
    # sibling of that outage stays silent.
    orchestration._runner_stream_recovered("runner_d", 3.0)
    second_era = epoch("runner_d", 4.0)
    assert second_era != first_era
    assert due("runner_d", 4.0, second_era, 5.0)
    assert not due("runner_d", 4.5, second_era, 6.0)


def test_outage_traceback_record_keeps_each_outages_log_for_its_late_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 90.0)
    due = orchestration._outage_traceback_due
    epoch = orchestration._runner_outage_epoch

    first_era = epoch("runner_e", 0.0)
    assert due("runner_e", 0.0, first_era, 1.0)
    orchestration._runner_stream_recovered("runner_e", 2.0)
    second_era = epoch("runner_e", 3.0)
    assert due("runner_e", 3.0, second_era, 4.0)
    # Delayed siblings of both outages alternate. Each outage's log still covers them.
    assert not due("runner_e", 0.0, first_era, 5.0)
    assert not due("runner_e", 3.5, second_era, 6.0)
    assert not due("runner_e", 0.5, first_era, 7.0)


def test_outage_traceback_record_is_capped_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 90.0)
    monkeypatch.setattr(orchestration, "_RUNNER_OUTAGE_TRACEBACK_MAX", 2)
    due = orchestration._outage_traceback_due

    assert due("runner_a", 0.0, 1, 1.0)
    assert due("runner_b", 1.0, 1, 2.0)
    # Re-logging runner_a makes runner_b the oldest, so the cap evicts it.
    assert due("runner_a", 2.5, 1, 3.0)
    assert due("runner_c", 3.0, 1, 4.0)
    assert list(orchestration._runner_outage_records) == ["runner_a", "runner_c"]
    # runner_a's outage is still remembered within the cap.
    assert not due("runner_a", 2.6, 1, 5.0)


@pytest.mark.parametrize("caused", [False, True])
def test_exception_attributes_match_a_traced_records_error_attributes(caused: bool) -> None:
    from omnigent.server.routes._sessions.orchestration import _RelayTransportLost

    try:
        try:
            raise ConnectionError("tunnel closed")
        except ConnectionError as cause:
            if caused:
                raise _RelayTransportLost(intentional=False) from cause
            raise _RelayTransportLost(intentional=False) from None
    except _RelayTransportLost as lost:
        exc = lost
    record = logging.LogRecord(
        "omnigent", logging.WARNING, __file__, 1, "lost", (), (type(exc), exc, exc.__traceback__)
    )
    stamped: dict[str, str] = {}
    _stamp_error_dimensions(stamped, record)
    stamped.pop("error_phase", None)

    assert exception_attributes(exc) == stamped
