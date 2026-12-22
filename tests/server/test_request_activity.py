"""Unit tests for request activity records (``omnigent.server.request_activity``)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import opentelemetry._logs as otel_logs
import pytest
import sqlalchemy as sa
from opentelemetry._logs import _internal as otel_logs_internal
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from omnigent.server import request_activity
from omnigent.server.request_activity import (
    COMMENT_CREATED,
    SESSION_CREATED,
    TURN_COMPLETED,
    emit_request_activity,
    request_activity_enabled,
)
from omnigent.server.routes._sessions.helpers import (
    _emit_create_session,
    _emit_turn_completion,
    _read_session_for_activity,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements
from tests.server._request_activity_capture import CapturedRecords
from tests.server._request_activity_capture import (
    request_activity_records as request_activity_records,
)

_KNOB = "OMNIGENT_OTEL_REQUEST_ACTIVITY_LOGS"
_TELEMETRY = "OMNIGENT_TELEMETRY_ENABLED"


@pytest.fixture()
def fresh_logger() -> Iterator[None]:
    """Resolve the request activity logger again in this test, and after it."""
    request_activity._request_activity_logger.cache_clear()
    try:
        yield
    finally:
        request_activity._request_activity_logger.cache_clear()


@pytest.fixture()
def provider_records(monkeypatch: pytest.MonkeyPatch) -> Iterator[CapturedRecords]:
    """An in-memory logger provider behind the request activity logger, with the
    knob left to the environment (unlike ``request_activity_records``)."""
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = provider.get_logger(request_activity.REQUEST_ACTIVITY_LOGGER_NAME)
    monkeypatch.setattr(request_activity, "_request_activity_logger", lambda: logger)
    try:
        yield CapturedRecords(exporter)
    finally:
        provider.shutdown()


def _create_session_record() -> None:
    _emit_create_session(
        session_id="conv_1", conv=None, is_fork=False, agent_source="existing", http_status=201
    )


@pytest.mark.parametrize(
    "env",
    [{}, {_TELEMETRY: "true"}, {_KNOB: "true"}, {_TELEMETRY: "true", _KNOB: "false"}],
    ids=["neither", "telemetry-only", "knob-only", "knob-false"],
)
def test_knob_off_emits_nothing(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, provider_records: CapturedRecords
) -> None:
    """A provider that would record is not enough: the knob and the master opt-in
    must both be on."""
    monkeypatch.delenv(_TELEMETRY, raising=False)
    monkeypatch.delenv(_KNOB, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert request_activity_enabled(SESSION_CREATED) is False
    _create_session_record()

    assert provider_records.names() == []


def test_knob_and_telemetry_on_emit_to_the_provider(
    monkeypatch: pytest.MonkeyPatch, provider_records: CapturedRecords
) -> None:
    monkeypatch.setenv(_TELEMETRY, "true")
    monkeypatch.setenv(_KNOB, "true")

    assert request_activity_enabled(SESSION_CREATED) is True
    _create_session_record()

    (attributes,) = provider_records.named(SESSION_CREATED)
    assert attributes["session.id"] == "conv_1"
    assert attributes["http.response.status_code"] == 201
    assert attributes["omnigent.session.agent_source"] == "existing"
    # Unknown values are left off, not recorded as "" or 0.
    assert "omnigent.agent.id" not in attributes
    assert "omnigent.session.harness" not in attributes


def test_knob_on_without_a_provider_emits_nothing(
    monkeypatch: pytest.MonkeyPatch, fresh_logger: None
) -> None:
    """With no logger provider installed, the API's logger is disabled, so nothing
    is prepared or emitted."""
    monkeypatch.setenv(_TELEMETRY, "true")
    monkeypatch.setenv(_KNOB, "true")
    monkeypatch.setattr(otel_logs_internal, "_LOGGER_PROVIDER", None)

    class _UnreadConversation:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"a disabled record reads nothing, read {name}")

    assert request_activity_enabled(SESSION_CREATED) is False
    _emit_create_session(
        session_id="conv_1",
        conv=_UnreadConversation(),  # type: ignore[arg-type]
        is_fork=False,
        agent_source="existing",
        http_status=201,
    )
    emit_request_activity(COMMENT_CREATED, {"session.id": "conv_1"})


async def test_knob_on_without_a_provider_skips_the_turn_session_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, fresh_logger: None
) -> None:
    """With no logger provider, a turn's end runs no query for its record."""
    monkeypatch.setenv(_TELEMETRY, "true")
    monkeypatch.setenv(_KNOB, "true")
    monkeypatch.setattr(otel_logs_internal, "_LOGGER_PROVIDER", None)
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()

    with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
        await _emit_turn_completion(session.id, "response.completed", {}, store)

    assert statements == []


def test_api_without_logger_enabled_turns_records_off(
    monkeypatch: pytest.MonkeyPatch, fresh_logger: None, caplog: pytest.LogCaptureFixture
) -> None:
    """An opentelemetry-api older than 1.45 has no ``Logger.enabled()``: records stay off."""
    monkeypatch.setenv(_TELEMETRY, "true")
    monkeypatch.setenv(_KNOB, "true")

    class _OldLogger:
        def emit(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("an unsupported API is never emitted to")

    monkeypatch.setattr(otel_logs, "get_logger", lambda name: _OldLogger())

    with caplog.at_level(logging.WARNING, logger=request_activity.__name__):
        assert request_activity_enabled(SESSION_CREATED) is False
        emit_request_activity(SESSION_CREATED, {"session.id": "conv_1"})

    assert "opentelemetry-api 1.45" in caplog.text


def test_emit_and_enabled_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_TELEMETRY, "true")
    monkeypatch.setenv(_KNOB, "true")

    class _BrokenLogger:
        def enabled(self, **kwargs: Any) -> bool:
            raise RuntimeError("broken provider")

        def emit(self, **kwargs: Any) -> None:
            raise RuntimeError("broken provider")

    monkeypatch.setattr(request_activity, "_request_activity_logger", lambda: _BrokenLogger())

    assert request_activity_enabled(SESSION_CREATED) is False
    emit_request_activity(SESSION_CREATED, {"session.id": "conv_1"})


async def test_turn_completion_records_the_turns_own_usage_and_timing(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A responses-API turn's own usage wins over the session's stored totals."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    sub_agent = store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
    store.set_session_usage(sub_agent.id, {"input_tokens": 999})
    event = {
        "type": "response.failed",
        "response": {
            "error": {"code": "rate_limited"},
            "usage": {
                "model": "gpt-test",
                "input_tokens": 120,
                "output_tokens": 0,
                "cache_read_input_tokens": 80,
            },
        },
    }

    await _emit_turn_completion(
        sub_agent.id,
        "response.failed",
        event,
        store,
        duration_ms=1200,
        time_to_first_token_ms=300,
        tool_call_count=2,
    )

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes == {
        "session.id": sub_agent.id,
        "omnigent.turn.final_status": "failed",
        "omnigent.session.root_id": root.id,
        "omnigent.session.is_sub_agent": True,
        "error.type": "rate_limited",
        "omnigent.turn.duration_ms": 1200,
        "omnigent.turn.time_to_first_token_ms": 300,
        "omnigent.turn.tool_call_count": 2,
        "gen_ai.response.model": "gpt-test",
        "gen_ai.usage.input_tokens": 120,
        # A reported 0 is a real 0; an unreported bucket is left off.
        "gen_ai.usage.output_tokens": 0,
        "gen_ai.usage.cache_read.input_tokens": 80,
    }


async def test_turn_completion_without_turn_usage_records_the_session_totals(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A native turn reports no per-turn usage: the record carries the session's
    stored cumulative usage, and its model when the session used just one."""
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    store.set_session_usage(
        session.id,
        {
            "input_tokens": 500,
            "output_tokens": 40,
            "cache_read_input_tokens": 300,
            "by_model": {"claude-test": {"input_tokens": 500}},
        },
    )

    await _emit_turn_completion(
        session.id, "response.completed", {"response": {"status": "completed"}}, store
    )

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes == {
        "session.id": session.id,
        "omnigent.turn.final_status": "completed",
        # A top-level session is its own root.
        "omnigent.session.root_id": session.id,
        "omnigent.session.is_sub_agent": False,
        "omnigent.session.usage.model": "claude-test",
        "omnigent.session.usage.input_tokens": 500,
        "omnigent.session.usage.output_tokens": 40,
        "omnigent.session.usage.cache_read_input_tokens": 300,
    }


async def test_turn_completion_survives_a_failed_session_read(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A database error on the session read still records the turn, with the
    session's attributes left off rather than guessed."""
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()

    def fail(*args: Any) -> None:
        raise sa.exc.OperationalError("SELECT", {}, Exception("database is down"))

    sa.event.listen(sa.Engine, "before_cursor_execute", fail)
    try:
        await _emit_turn_completion(session.id, "response.cancelled", {}, store)
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", fail)

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes == {
        "session.id": session.id,
        "omnigent.turn.final_status": "cancelled",
    }


async def test_activity_session_reads_skip_labels(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """The session reads a record needs never load the session's labels, which no
    record uses and which have no bound."""
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(labels={"team": "core"})

    with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
        conv, _harness = _read_session_for_activity(store, session.id)
        await _emit_turn_completion(session.id, "response.completed", {}, store)

    assert conv is not None and conv.id == session.id
    assert statements
    assert [sql for sql in statements if "conversation_labels" in sql] == []
    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["omnigent.session.root_id"] == session.id


async def test_turn_completion_reuses_the_callers_row(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A row the relay already read is used as is: the record reads nothing more."""
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    row = store.get_conversation(session.id)

    with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
        await _emit_turn_completion(session.id, "response.completed", {}, store, conversation=row)

    assert statements == []
    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["omnigent.session.root_id"] == session.id
