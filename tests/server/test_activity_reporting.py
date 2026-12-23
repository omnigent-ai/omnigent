"""The server activity observer: installation, guarantees, value types and the store projection."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import (
    CommentCreated,
    RelayTurnTimer,
    ServerActivity,
    SessionFacts,
    TurnEnded,
    TurnUsage,
    UsageTotals,
)
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationActivityFacts, ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server._activity_capture import RecordingObserver, SelectiveObserver, TakesCall


def _comment(comment_id: str = "cmt_1") -> CommentCreated:
    return CommentCreated(
        session_id="conv_1", http_status=None, actor_id="user_1", comment_id=comment_id
    )


class _Raising:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def handle(self, activity: ServerActivity) -> None:
        raise self.exc


class _RaisingTakes(RecordingObserver):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    def takes(
        self,
        activity_type: type[ServerActivity],
        *,
        observed_at: str | None = None,
        session_id: str | None = None,
        response_id: str | None = None,
    ) -> bool:
        raise self.exc


def _app(db_uri: str, tmp_path: Path, **kwargs: Any) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        **kwargs,
    )


# -- installation -----------------------------------------------------------------


def test_the_default_observes_nothing_and_takes_nothing() -> None:
    assert activity_reporting.server_activity_observed() is False
    assert activity_reporting.server_activity_taken(TurnEnded, observed_at="stream") is False
    assert (
        activity_reporting.server_activity_taken(
            TurnEnded, observed_at="stream", session_id="conv_1", response_id="resp_1"
        )
        is False
    )
    assert activity_reporting.server_activity_taken(CommentCreated) is False
    activity_reporting.report_server_activity(_comment())


def test_an_installed_observer_receives_reports_until_none_is_installed() -> None:
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    assert activity_reporting.server_activity_observed() is True
    activity_reporting.report_server_activity(_comment("cmt_a"))
    activity_reporting.install_server_activity_observer(None)
    assert activity_reporting.server_activity_observed() is False
    activity_reporting.report_server_activity(_comment("cmt_b"))
    assert [a.comment_id for a in observer.of(CommentCreated)] == ["cmt_a"]


def test_create_app_installs_the_observer_it_is_passed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path, activity_observer=observer)
    activity_reporting.report_server_activity(_comment())
    assert observer.of(CommentCreated) == [_comment()]


def test_a_later_create_app_without_an_observer_installs_the_default(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path / "first", activity_observer=observer)
    _app(db_uri, tmp_path / "second")
    assert activity_reporting.server_activity_observed() is False
    activity_reporting.report_server_activity(_comment())
    assert observer.activities == []


async def test_the_lifespan_keeps_the_observer_create_app_installed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    app = _app(db_uri, tmp_path, activity_observer=observer)
    async with app.router.lifespan_context(app):
        activity_reporting.report_server_activity(_comment("cmt_during"))
    activity_reporting.report_server_activity(_comment("cmt_after"))
    assert [a.comment_id for a in observer.of(CommentCreated)] == ["cmt_during", "cmt_after"]


# -- guarantees -------------------------------------------------------------------


def test_an_observer_exception_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    activity_reporting.install_server_activity_observer(_Raising(RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        activity_reporting.report_server_activity(_comment())
    assert [r.getMessage() for r in caplog.records] == [
        "server activity observer failed on omnigent.comment.created"
    ]


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), KeyboardInterrupt()])
def test_a_base_exception_from_handle_propagates(exc: BaseException) -> None:
    activity_reporting.install_server_activity_observer(_Raising(exc))
    with pytest.raises(type(exc)):
        activity_reporting.report_server_activity(_comment())


def test_an_observer_without_takes_takes_everything() -> None:
    activity_reporting.install_server_activity_observer(RecordingObserver())
    assert activity_reporting.server_activity_taken(TurnEnded, observed_at="stream") is True
    assert activity_reporting.server_activity_taken(TurnEnded, observed_at="status") is True
    assert activity_reporting.server_activity_taken(CommentCreated) is True


def test_takes_answers_per_type_and_sighting() -> None:
    observer = SelectiveObserver(
        lambda call: call.activity_type is TurnEnded and call.observed_at == "status"
    )
    activity_reporting.install_server_activity_observer(observer)
    assert activity_reporting.server_activity_taken(TurnEnded, observed_at="status") is True
    assert activity_reporting.server_activity_taken(TurnEnded, observed_at="stream") is False
    assert activity_reporting.server_activity_taken(CommentCreated) is False
    assert observer.takes_calls == [
        TakesCall(TurnEnded, "status"),
        TakesCall(TurnEnded, "stream"),
        TakesCall(CommentCreated),
    ]


@pytest.mark.parametrize("response_id", ["resp_1", None])
def test_takes_gets_the_turn_key_it_is_asked_with(response_id: str | None) -> None:
    observer = SelectiveObserver(lambda call: call.response_id != "resp_1")
    activity_reporting.install_server_activity_observer(observer)
    taken = activity_reporting.server_activity_taken(
        TurnEnded, observed_at="stream", session_id="conv_1", response_id=response_id
    )
    assert taken is (response_id is None)
    assert observer.takes_calls == [TakesCall(TurnEnded, "stream", "conv_1", response_id)]


def test_takes_that_raises_counts_as_false_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    activity_reporting.install_server_activity_observer(_RaisingTakes(RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        assert activity_reporting.server_activity_taken(TurnEnded, observed_at="stream") is False
    assert [r.getMessage() for r in caplog.records] == [
        "server activity observer's takes failed for omnigent.turn.ended"
    ]


def test_a_cancelled_takes_propagates() -> None:
    activity_reporting.install_server_activity_observer(_RaisingTakes(asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        activity_reporting.server_activity_taken(TurnEnded, observed_at="status")


class _Coded(Exception):
    def __init__(self, http_status: object) -> None:
        super().__init__("coded")
        self.http_status = http_status


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (HTTPException(status_code=409), (409, "http_exception")),
        (_Coded(422), (422, "omnigent_error")),
        (_Coded(True), (500, "other")),
        (_Coded("404"), (500, "other")),
        (RuntimeError("boom"), (500, "other")),
    ],
)
def test_a_failure_reports_its_real_status(exc: BaseException, expected: tuple[int, str]) -> None:
    assert activity_reporting._failure_status(exc) == expected


# -- value types ------------------------------------------------------------------


def test_turn_usage_carries_counts_as_reported() -> None:
    usage = TurnUsage.of(
        {
            "model": "model-a",
            "input_tokens": 0,
            "output_tokens": -3,
            "cache_read_input_tokens": math.inf,
            "cache_creation_input_tokens": True,
        }
    )
    assert usage == TurnUsage(
        model="model-a",
        input_tokens=0,
        output_tokens=-3,
        cache_read_input_tokens=math.inf,
        cache_creation_input_tokens=None,
    )


@pytest.mark.parametrize("raw", [None, [], "usage", 3])
def test_usage_that_is_not_a_dict_is_none(raw: object) -> None:
    assert TurnUsage.of(raw) is None
    assert UsageTotals.of(raw) is None


def test_turn_usage_without_a_string_model_has_no_model() -> None:
    assert TurnUsage.of({"model": 7, "input_tokens": "12"}) == TurnUsage(
        model=None,
        input_tokens=None,
        output_tokens=None,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
    )


def test_usage_totals_name_the_models_in_stored_order() -> None:
    totals = UsageTotals.of(
        {"input_tokens": 40, "by_model": {"model-b": {}, "model-a": {}}, "total_tokens": 9}
    )
    assert totals == UsageTotals(
        input_tokens=40,
        output_tokens=None,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
        models=("model-b", "model-a"),
    )
    assert UsageTotals.of({"by_model": ["model-a"]}).models == ()


# -- the relay turn timer ---------------------------------------------------------


_FACTS = ConversationActivityFacts(
    id="conv_1",
    agent_id="agt_1",
    kind="default",
    parent_conversation_id=None,
    root_conversation_id="conv_1",
    host_id=None,
    model_override=None,
    cost_control_mode_override=None,
    session_usage={"input_tokens": 30, "by_model": {"model-a": {}}},
)


class _FactsStore:
    """Answers ``get_activity_facts`` with a fixed value, or raises it."""

    def __init__(self, answer: ConversationActivityFacts | Exception | None) -> None:
        self.answer = answer
        self.reads: list[tuple[str, bool]] = []

    def get_activity_facts(
        self, conversation_id: str, *, with_usage: bool = False
    ) -> ConversationActivityFacts | None:
        self.reads.append((conversation_id, with_usage))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    """The timer's clock: each read pops the next value."""
    ticks: list[float] = []
    fake_time = SimpleNamespace(monotonic=lambda: ticks.pop(0))
    monkeypatch.setattr(activity_reporting, "time", fake_time)
    yield ticks
    assert ticks == []


async def _deliver(
    timer: RelayTurnTimer, store: _FactsStore, evt_type: str, event: dict[str, Any]
) -> None:
    await timer.saw_delivered_event(
        evt_type,
        event,
        session_id="conv_1",
        turn_response_id="resp_1",
        conversation_store=store,  # type: ignore[arg-type]
    )


async def test_a_timed_turn_reports_its_timings_and_tool_calls(
    activity_reports: RecordingObserver, clock: list[float]
) -> None:
    clock.extend([10.0, 10.25, 11.5])
    store = _FactsStore(_FACTS)
    timer = RelayTurnTimer()
    timer.saw_stream_event("response.in_progress")
    timer.saw_stream_event("response.in_progress")
    timer.saw_stream_event("response.output_text.delta")
    timer.saw_stream_event("response.output_text.delta")
    for item_type in ("function_call", "message", "function_call"):
        await _deliver(timer, store, "response.output_item.done", {"item": {"type": item_type}})
    await _deliver(
        timer,
        store,
        "response.completed",
        {"response": {"usage": {"model": "model-a", "output_tokens": 5}}},
    )
    [ended] = activity_reports.of(TurnEnded)
    assert ended == TurnEnded(
        session_id="conv_1",
        http_status=None,
        response_id="resp_1",
        terminal_event="response.completed",
        observed_at="stream",
        session=SessionFacts.of_projection(_FACTS),
        usage=TurnUsage(
            model="model-a",
            input_tokens=None,
            output_tokens=5,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=None,
        ),
        session_usage=UsageTotals(
            input_tokens=30,
            output_tokens=None,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=None,
            models=("model-a",),
        ),
        duration_ms=1500,
        time_to_first_token_ms=250,
        tool_call_count=2,
    )
    assert store.reads == [("conv_1", True)]


async def test_an_untimed_turn_reports_no_timings_and_the_timer_resets(
    activity_reports: RecordingObserver, clock: list[float]
) -> None:
    # Each terminal reads the clock once; the in_progress reads it to arm.
    clock.extend([1.0, 2.0, 3.0, 4.0])
    store = _FactsStore(_FACTS)
    timer = RelayTurnTimer()
    # Not armed: a delta and a function call before any in_progress are not counted.
    timer.saw_stream_event("response.output_text.delta")
    await _deliver(timer, store, "response.output_item.done", {"item": {"type": "function_call"}})
    await _deliver(timer, store, "response.failed", {"response": {"error": {"code": "boom"}}})
    timer.saw_stream_event("response.in_progress")
    await _deliver(timer, store, "response.incomplete", {})
    await _deliver(timer, store, "response.completed", {})
    first, second, third = activity_reports.of(TurnEnded)
    assert (first.duration_ms, first.time_to_first_token_ms, first.tool_call_count) == (
        None,
        None,
        None,
    )
    assert first.error_code == "boom"
    assert first.usage is None
    assert (second.duration_ms, second.time_to_first_token_ms, second.tool_call_count) == (
        1000,
        None,
        0,
    )
    assert (third.duration_ms, third.tool_call_count) == (None, None)
    assert [a.terminal_event for a in (first, second, third)] == [
        "response.failed",
        "response.incomplete",
        "response.completed",
    ]


async def test_events_that_are_not_terminal_report_nothing(
    activity_reports: RecordingObserver,
) -> None:
    store = _FactsStore(_FACTS)
    timer = RelayTurnTimer()
    for evt_type in ("response.created", "response.output_text.delta", "response.in_progress"):
        await _deliver(timer, store, evt_type, {})
    assert activity_reports.activities == []
    assert store.reads == []


@pytest.mark.parametrize(
    ("answer", "read_error"), [(None, None), (RuntimeError("down"), "RuntimeError")]
)
async def test_a_turn_end_whose_session_read_fails_still_reports(
    activity_reports: RecordingObserver, answer: Exception | None, read_error: str | None
) -> None:
    await _deliver(RelayTurnTimer(), _FactsStore(answer), "response.completed", {})
    [ended] = activity_reports.of(TurnEnded)
    assert ended.session is None
    assert ended.session_usage is None
    assert ended.session_read_error == read_error


async def test_a_malformed_session_read_still_reports(activity_reports: RecordingObserver) -> None:
    store = _FactsStore(SimpleNamespace(id="conv_1"))  # type: ignore[arg-type]
    await _deliver(RelayTurnTimer(), store, "response.completed", {})
    [ended] = activity_reports.of(TurnEnded)
    assert (ended.session, ended.session_usage) == (None, None)
    assert ended.session_read_error == "AttributeError"


async def test_a_turn_end_after_the_observer_is_removed_reads_nothing() -> None:
    store = _FactsStore(_FACTS)
    await _deliver(RelayTurnTimer(), store, "response.completed", {})
    assert store.reads == []


async def test_a_cancelled_session_read_propagates(activity_reports: RecordingObserver) -> None:
    class _Cancelled(_FactsStore):
        def get_activity_facts(
            self, conversation_id: str, *, with_usage: bool = False
        ) -> ConversationActivityFacts | None:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _deliver(RelayTurnTimer(), _Cancelled(None), "response.completed", {})
    assert activity_reports.activities == []


@pytest.mark.parametrize("turn_response_id", [None, "", 7])
async def test_a_turn_without_a_response_id_reports_none(
    activity_reports: RecordingObserver, turn_response_id: object
) -> None:
    await RelayTurnTimer().saw_delivered_event(
        "response.completed",
        {},
        session_id="conv_1",
        turn_response_id=turn_response_id,
        conversation_store=_FactsStore(_FACTS),  # type: ignore[arg-type]
    )
    [ended] = activity_reports.of(TurnEnded)
    assert ended.response_id is None


# -- the store projection ---------------------------------------------------------


_AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
_HOST_ID = "4f64b6ee625f4e8259185c35c6e63f3d"
_CHILD_HOST_ID = "3f866cafac81246fb60ae6ceb1a738da"


def _seed(store: SqlAlchemyConversationStore, db_uri: str) -> tuple[str, str]:
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=_AGENT_ID, name="test-agent", bundle_location="fake/bundle"
    )
    parent = store.create_conversation(
        agent_id=_AGENT_ID,
        host_id=_HOST_ID,
        workspace="/workspace",
        model_override="model-a",
        cost_control_mode_override="on",
    )
    child = store.create_conversation(
        parent_conversation_id=parent.id, host_id=_CHILD_HOST_ID, workspace="/workspace"
    )
    store.set_session_usage(
        parent.id, {"input_tokens": 12, "by_model": {"model-a": {"input_tokens": 12}}}
    )
    return parent.id, child.id


@pytest.mark.parametrize("with_usage", [False, True])
def test_the_projection_matches_the_conversation(db_uri: str, with_usage: bool) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent_id, child_id = _seed(store, db_uri)
    for session_id in (parent_id, child_id):
        conv = store.get_conversation(session_id)
        assert conv is not None
        facts = store.get_activity_facts(session_id, with_usage=with_usage)
        assert facts is not None
        assert SessionFacts.of_projection(facts) == SessionFacts.of(conv)
        assert facts.session_usage == (conv.session_usage if with_usage else None)
        # The default the base class provides gives the same answer.
        assert (
            ConversationStore.get_activity_facts(store, session_id, with_usage=with_usage) == facts
        )


def test_the_projection_of_a_session_without_usage_has_empty_usage(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    facts = store.get_activity_facts(conv.id, with_usage=True)
    assert facts is not None
    assert facts.session_usage == {}


def test_the_projection_of_a_missing_session_is_none(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    missing = "5f1c0d7e9a2b4c6d8e0f1a2b3c4d5e6f"
    assert store.get_activity_facts(missing) is None
    assert ConversationStore.get_activity_facts(store, missing) is None


@pytest.mark.parametrize("with_usage", [False, True])
def test_the_projection_never_reads_session_state_or_labels(db_uri: str, with_usage: bool) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent_id, _ = _seed(store, db_uri)
    with recorded_statements(db_uri) as statements:
        store.get_activity_facts(parent_id, with_usage=with_usage)
    assert not any(is_write_statement(s) for s in statements)
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2
    joined = "\n".join(selects).lower()
    assert "session_state" not in joined
    assert "labels" not in joined
    assert ("session_usage" in joined) is with_usage


def test_session_facts_agree_across_their_sources(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent_id, _ = _seed(store, db_uri)
    conv = store.get_conversation(parent_id)
    facts = store.get_activity_facts(parent_id)
    assert conv is not None
    assert facts is not None
    assert isinstance(facts, ConversationActivityFacts)
    assert SessionFacts.of(conv) == SessionFacts(
        id=parent_id,
        agent_id=_AGENT_ID,
        kind="default",
        parent_id=None,
        root_id=parent_id,
        host_id=_HOST_ID,
        model_override="model-a",
        cost_control_mode_override="on",
    )
