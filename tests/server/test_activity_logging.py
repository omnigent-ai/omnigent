"""The server activity observer: installation and the ``activity_log`` scope."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.activity_logging import (
    ActivityLog,
    activity_log,
    install_server_activity_observer,
    log_activity,
)
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.server.helpers import RecordingObserver, observe_activity


class _Stop(BaseException):
    """A ``BaseException`` that isn't an ``Exception``, as a cancellation is."""


class _RaisingHandle(RecordingObserver):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    def handle(self, activity: ActivityLog) -> None:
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


def test_an_installed_observer_receives_logs_until_none_is_installed() -> None:
    observer = observe_activity()
    log_activity("comment.created", session_id="conv_a")
    # With None installed, nothing is logged.
    install_server_activity_observer(None)
    log_activity("comment.created", session_id="conv_b")
    assert [r.session_id for r in observer.logs] == ["conv_a"]


def test_create_app_installs_the_observer_it_is_passed_until_the_next_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    _app(db_uri, tmp_path / "first", activity_observer=observer)
    log_activity("comment.created", session_id="first")
    # A later app passed no observer, so it removes this one.
    _app(db_uri, tmp_path / "second")
    log_activity("comment.created", session_id="second")
    assert [r.session_id for r in observer.logs] == ["first"]


async def test_the_lifespan_keeps_the_observer_create_app_installed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    observer = RecordingObserver()
    app = _app(db_uri, tmp_path, activity_observer=observer)
    async with app.router.lifespan_context(app):
        log_activity("comment.created", session_id="during")
    log_activity("comment.created", session_id="after")
    assert [r.session_id for r in observer.logs] == ["during", "after"]


# -- the activity_log scope -------------------------------------------------------


def test_a_scope_logs_what_its_block_filled_in_once_it_ends() -> None:
    observer = observe_activity()
    body = object()
    with activity_log("session.forked", http_status=201, body=body, joined=False) as activity:
        assert observer.logs == []
        activity.session_id = "conv_1"
        activity.result = "the fork"
        activity.attributes["reason"] = "x"
    # An operation with nothing left to run logs at the call.
    log_activity("session.status", session_id="conv_2", status="idle", response_id=None)
    [logged, at_once] = observer.logs
    assert logged is activity
    assert (logged.name, logged.session_id, logged.http_status) == (
        "session.forked",
        "conv_1",
        201,
    )
    assert logged.body is body
    assert logged.result == "the fork"
    assert logged.error is None
    assert logged.attributes == {"joined": False, "reason": "x"}
    assert (at_once.name, at_once.session_id) == ("session.status", "conv_2")
    assert at_once.attributes == {"status": "idle", "response_id": None}


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (OmnigentError("gone", code=ErrorCode.NOT_FOUND), 404),
        (HTTPException(status_code=422), 422),
        (RuntimeError("boom"), None),
    ],
)
def test_a_scope_logs_a_failure_with_the_status_its_error_carries(
    exc: Exception, status: int | None
) -> None:
    observer = observe_activity()
    with pytest.raises(type(exc)), activity_log("shell.run", http_status=200) as activity:
        activity.attributes["environment_id"] = "env_1"
        raise exc
    [logged] = observer.logs
    assert logged.error is exc
    assert logged.http_status == status
    # What the block set before it failed stays on the log.
    assert logged.attributes == {"environment_id": "env_1"}


async def test_a_cancelled_scope_logs_nothing() -> None:
    observer = observe_activity()

    async def run() -> None:
        with activity_log("session.created"):
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observer.logs == []


# -- guarantees -------------------------------------------------------------------


def test_an_observer_exception_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_server_activity_observer(_RaisingHandle(RuntimeError("boom")))
    with caplog.at_level(logging.WARNING, logger="omnigent.server.activity_logging"):
        with activity_log("comment.created") as activity:
            activity.result = "kept"
        with pytest.raises(ValueError, match="the operation's own"):
            with activity_log("comment.created"):
                raise ValueError("the operation's own")
    assert [r.getMessage() for r in caplog.records] == [
        "server activity observer failed on comment.created",
        "server activity observer failed on comment.created",
    ]


def test_a_base_exception_from_handle_propagates() -> None:
    install_server_activity_observer(_RaisingHandle(_Stop()))
    with pytest.raises(_Stop):
        log_activity("comment.created")
