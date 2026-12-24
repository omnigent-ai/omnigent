"""The server activity observer: installation, its guarantees, and the relay stream guard."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.entities import Comment
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import CommentCreated, RelayStreamObserver, ServerActivity
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.server._activity_capture import RecordingObserver, RecordingRelayStream


def _comment(comment_id: str = "cmt_1") -> CommentCreated:
    comment = Comment(
        id=comment_id,
        conversation_id="conv_1",
        path="README.md",
        start_index=0,
        end_index=1,
        body="Looks good",
        status="draft",
        created_at=1,
        updated_at=1,
    )
    return CommentCreated(
        session_id="conv_1", http_status=None, actor_id="user_1", comment=comment
    )


def _comment_ids(observer: RecordingObserver) -> list[str]:
    return [a.comment.id for a in observer.of(CommentCreated)]


class _RaisingHandle(RecordingObserver):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    async def handle(self, activity: ServerActivity) -> None:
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

    async def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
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


async def test_the_default_observes_nothing() -> None:
    assert activity_reporting.server_activity_observed() is False
    await activity_reporting.report_server_activity(_comment())
    assert activity_reporting.open_relay_stream("conv_1", _store()) is None


async def test_an_installed_observer_receives_reports_until_none_is_installed() -> None:
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    assert activity_reporting.server_activity_observed() is True
    await activity_reporting.report_server_activity(_comment("cmt_a"))
    activity_reporting.install_server_activity_observer(None)
    assert activity_reporting.server_activity_observed() is False
    await activity_reporting.report_server_activity(_comment("cmt_b"))
    assert _comment_ids(observer) == ["cmt_a"]


async def test_a_report_is_handed_over_as_built() -> None:
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    activity = _comment()
    await activity_reporting.report_server_activity(activity)
    assert observer.activities == [activity]
    assert observer.activities[0] is activity


async def test_create_app_installs_the_observer_it_is_passed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path, activity_observer=observer)
    await activity_reporting.report_server_activity(_comment())
    assert _comment_ids(observer) == ["cmt_1"]


async def test_a_later_create_app_without_an_observer_installs_the_default(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path / "first", activity_observer=observer)
    _app(db_uri, tmp_path / "second")
    assert activity_reporting.server_activity_observed() is False
    await activity_reporting.report_server_activity(_comment())
    assert observer.activities == []


async def test_the_lifespan_keeps_the_observer_create_app_installed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    app = _app(db_uri, tmp_path, activity_observer=observer)
    async with app.router.lifespan_context(app):
        await activity_reporting.report_server_activity(_comment("cmt_during"))
    await activity_reporting.report_server_activity(_comment("cmt_after"))
    assert _comment_ids(observer) == ["cmt_during", "cmt_after"]


# -- guarantees -------------------------------------------------------------------


async def test_an_observer_exception_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    activity_reporting.install_server_activity_observer(_RaisingHandle(RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        await activity_reporting.report_server_activity(_comment())
    assert [r.getMessage() for r in caplog.records] == [
        "server activity observer failed on CommentCreated"
    ]


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), KeyboardInterrupt()])
async def test_a_base_exception_from_handle_propagates(exc: BaseException) -> None:
    activity_reporting.install_server_activity_observer(_RaisingHandle(exc))
    with pytest.raises(type(exc)):
        await activity_reporting.report_server_activity(_comment())


# -- the relay stream -------------------------------------------------------------


def test_an_observer_that_declines_a_stream_gets_none() -> None:
    observer = RecordingObserver(watch_relay=False)
    activity_reporting.install_server_activity_observer(observer)
    assert activity_reporting.open_relay_stream("conv_1", _store()) is None


async def test_a_stream_sees_what_the_relay_passes_it() -> None:
    stream = RecordingRelayStream("conv_1")
    activity_reporting.install_server_activity_observer(_GivesStream(stream))
    opened = activity_reporting.open_relay_stream("conv_1", _store())
    assert opened is not None
    event = {"type": "response.completed", "response": {"id": "resp_1"}}
    opened.saw("response.completed", event)
    opened.delivered("response.completed", event)
    await opened.turn_ended(event, response_id="resp_1")
    assert stream.saw_events == [("response.completed", event)]
    assert stream.delivered_events == [("response.completed", event)]
    assert stream.turn_ends == [(event, "resp_1")]
    assert stream.turn_ends[0][0] is event


def test_a_stream_that_fails_to_open_is_logged_and_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    activity_reporting.install_server_activity_observer(_RaisingOpen(RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        assert activity_reporting.open_relay_stream("conv_1", _store()) is None
    assert [r.getMessage() for r in caplog.records] == [
        "server activity relay observer failed to open"
    ]


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), KeyboardInterrupt()])
def test_a_base_exception_from_opening_a_stream_propagates(exc: BaseException) -> None:
    activity_reporting.install_server_activity_observer(_RaisingOpen(exc))
    with pytest.raises(type(exc)):
        activity_reporting.open_relay_stream("conv_1", _store())


async def test_a_stream_exception_is_logged_and_never_reaches_the_relay(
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
        await opened.turn_ended(event, response_id=None)
    assert [r.getMessage() for r in caplog.records] == [
        "server activity relay observer failed on response.completed",
        "server activity relay observer failed on response.completed",
        "server activity relay observer failed on a turn end",
    ]


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), KeyboardInterrupt()])
async def test_a_base_exception_from_a_stream_propagates(exc: BaseException) -> None:
    activity_reporting.install_server_activity_observer(_GivesStream(_RaisingStream(exc)))
    opened = activity_reporting.open_relay_stream("conv_1", _store())
    assert opened is not None
    event = {"type": "response.completed"}
    with pytest.raises(type(exc)):
        opened.saw("response.completed", event)
    with pytest.raises(type(exc)):
        opened.delivered("response.completed", event)
    with pytest.raises(type(exc)):
        await opened.turn_ended(event, response_id=None)
