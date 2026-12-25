"""The server activity observer: installation, the report scope, and the relay stream guard."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import (
    ActivityReport,
    RelayStreamObserver,
    activity_report,
    report_activity,
)
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.server._activity_capture import RecordingObserver, RecordingRelayStream


class _Stop(BaseException):
    """A ``BaseException`` that isn't an ``Exception``, as a cancellation is."""


def _names(observer: RecordingObserver) -> list[str]:
    return [r.name for r in observer.reports]


class _RaisingHandle(RecordingObserver):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    def handle(self, report: ActivityReport) -> None:
        raise self.exc


class _RaisingOpen(RecordingObserver):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    def relay_stream(
        self, session_id: str, conversation_store: object
    ) -> RelayStreamObserver | None:
        raise self.exc


class _RaisingStream(RecordingRelayStream):
    def __init__(self, exc: BaseException) -> None:
        super().__init__("conv_1")
        self.exc = exc

    def saw(self, evt_type: str, event: Mapping[str, Any]) -> None:
        raise self.exc

    def delivered(self, evt_type: str, event: Mapping[str, Any]) -> None:
        raise self.exc

    def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        raise self.exc


class _GivesStream(RecordingObserver):
    def __init__(self, stream: RecordingRelayStream) -> None:
        super().__init__()
        self.stream = stream

    def relay_stream(
        self, session_id: str, conversation_store: object
    ) -> RelayStreamObserver | None:
        return self.stream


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


def _store() -> ConversationStore:
    # The relay hands the observer its store; these tests never read it.
    return object()  # type: ignore[return-value]


# -- installation -----------------------------------------------------------------


def test_an_installed_observer_receives_reports_until_none_is_installed() -> None:
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    report_activity("comment.created", session_id="conv_a")
    # None installs the default, which observes nothing.
    activity_reporting.install_server_activity_observer(None)
    report_activity("comment.created", session_id="conv_b")
    assert activity_reporting.open_relay_stream("conv_1", _store()) is None
    assert [r.session_id for r in observer.reports] == ["conv_a"]


def test_create_app_installs_the_observer_it_is_passed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path, activity_observer=observer)
    report_activity("comment.created")
    assert _names(observer) == ["comment.created"]


def test_a_later_create_app_without_an_observer_installs_the_default(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path / "first", activity_observer=observer)
    _app(db_uri, tmp_path / "second")
    report_activity("comment.created")
    assert observer.reports == []


async def test_the_lifespan_keeps_the_observer_create_app_installed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    app = _app(db_uri, tmp_path, activity_observer=observer)
    async with app.router.lifespan_context(app):
        report_activity("comment.created", session_id="during")
    report_activity("comment.created", session_id="after")
    assert [r.session_id for r in observer.reports] == ["during", "after"]


# -- the report scope -------------------------------------------------------------


def test_a_scope_reports_what_its_block_filled_in_once_it_ends(
    activity_reports: RecordingObserver,
) -> None:
    body = object()
    with activity_report(
        "session.forked", actor_id="user_1", http_status=201, body=body, joined=False
    ) as report:
        assert activity_reports.reports == []
        report.session_id = "conv_1"
        report.result = "the fork"
        report.attributes["reason"] = "x"
    [reported] = activity_reports.reports
    assert reported is report
    assert (reported.name, reported.session_id, reported.actor_id, reported.http_status) == (
        "session.forked",
        "conv_1",
        "user_1",
        201,
    )
    assert reported.body is body
    assert reported.result == "the fork"
    assert reported.error is None
    assert reported.attributes == {"joined": False, "reason": "x"}


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (OmnigentError("gone", code=ErrorCode.NOT_FOUND), 404),
        (HTTPException(status_code=422), 422),
        (RuntimeError("boom"), None),
    ],
)
def test_a_scope_reports_a_failure_with_the_status_its_error_carries(
    activity_reports: RecordingObserver, exc: Exception, status: int | None
) -> None:
    with pytest.raises(type(exc)), activity_report("shell.run", http_status=200) as report:
        report.attributes["environment_id"] = "env_1"
        raise exc
    [reported] = activity_reports.reports
    assert reported.error is exc
    assert reported.http_status == status
    # What the block set before it failed stays on the report.
    assert reported.attributes == {"environment_id": "env_1"}


async def test_a_cancelled_scope_reports_nothing(activity_reports: RecordingObserver) -> None:
    async def run() -> None:
        with activity_report("session.created"):
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert activity_reports.reports == []


def test_report_activity_reports_once_at_the_call(activity_reports: RecordingObserver) -> None:
    report_activity("session.status", session_id="conv_1", status="idle", response_id=None)
    [reported] = activity_reports.reports
    assert (reported.name, reported.session_id) == ("session.status", "conv_1")
    assert reported.attributes == {"status": "idle", "response_id": None}


def test_with_no_observer_a_scope_hands_nothing_and_its_block_runs() -> None:
    ran = []
    with activity_report("comment.created") as report:
        ran.append(report)
    with pytest.raises(RuntimeError), activity_report("comment.created"):
        raise RuntimeError("boom")
    assert len(ran) == 1


# -- guarantees -------------------------------------------------------------------


def test_an_observer_exception_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    activity_reporting.install_server_activity_observer(_RaisingHandle(RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        with activity_report("comment.created") as report:
            report.result = "kept"
        with pytest.raises(ValueError, match="the operation's own"):
            with activity_report("comment.created"):
                raise ValueError("the operation's own")
    assert [r.getMessage() for r in caplog.records] == [
        "server activity observer failed on comment.created",
        "server activity observer failed on comment.created",
    ]


def test_a_base_exception_from_handle_propagates() -> None:
    activity_reporting.install_server_activity_observer(_RaisingHandle(_Stop()))
    with pytest.raises(_Stop):
        report_activity("comment.created")


# -- the relay stream -------------------------------------------------------------


def test_an_observer_that_declines_a_stream_gets_none() -> None:
    observer = RecordingObserver(watch_relay=False)
    activity_reporting.install_server_activity_observer(observer)
    assert activity_reporting.open_relay_stream("conv_1", _store()) is None


def test_a_stream_sees_what_the_relay_passes_it() -> None:
    stream = RecordingRelayStream("conv_1")
    activity_reporting.install_server_activity_observer(_GivesStream(stream))
    opened = activity_reporting.open_relay_stream("conv_1", _store())
    assert opened is not None
    event = {"type": "response.completed", "response": {"id": "resp_1"}}
    opened.saw("response.completed", event)
    opened.delivered("response.completed", event)
    opened.turn_ended(event, response_id="resp_1")
    assert stream.saw_events == [("response.completed", event)]
    assert stream.delivered_events == [("response.completed", event)]
    assert stream.turn_ends == [(event, "resp_1")]
    assert stream.turn_ends[0][0] is event


def test_a_stream_exception_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    activity_reporting.install_server_activity_observer(
        _GivesStream(_RaisingStream(RuntimeError("boom")))
    )
    opened = activity_reporting.open_relay_stream("conv_1", _store())
    assert opened is not None
    event = {"type": "response.completed"}
    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        opened.saw("response.completed", event)
        opened.delivered("response.completed", event)
        opened.turn_ended(event, response_id=None)
    assert len(caplog.records) == 3


def test_a_base_exception_from_opening_a_stream_propagates() -> None:
    activity_reporting.install_server_activity_observer(_RaisingOpen(_Stop()))
    with pytest.raises(_Stop):
        activity_reporting.open_relay_stream("conv_1", _store())


def test_a_base_exception_from_a_stream_propagates() -> None:
    exc = _Stop()
    activity_reporting.install_server_activity_observer(_GivesStream(_RaisingStream(exc)))
    opened = activity_reporting.open_relay_stream("conv_1", _store())
    assert opened is not None
    event = {"type": "response.completed"}
    with pytest.raises(_Stop):
        opened.saw("response.completed", event)
    with pytest.raises(_Stop):
        opened.delivered("response.completed", event)
    with pytest.raises(_Stop):
        opened.turn_ended(event, response_id=None)
