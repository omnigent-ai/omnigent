"""Activity reports from the comment, permission, file upload and shell routes.

Each route reports once its outcome is known, to the observer an embedding
application installs, with what the route has in hand: the stored comment, the
stored file's resource, the shell request's body, the permission granted or
revoked. A failed or refused operation reports the error it raised.
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.runtime import set_runner_router
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import ActivityReport
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._activity_capture import RecordingObserver
from tests.server.routes.test_session_resources import (  # noqa: F401 — runner_globals_reset is a fixture
    _FakeRunnerClient,
    _FakeRunnerRouter,
    _sessions_app,
    runner_globals_reset,
)
from tests.server.routes.test_sessions_upload_limits import (  # noqa: F401 — a fixture
    upload_client,
)

_ALICE = "alice@example.com"
_BOB = "bob@example.com"
_AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
_SHELL_RESULT = {
    "object": "session.environment.shell_result",
    "stdout": "hello\n",
    "stderr": "",
    "exit_code": 0,
    "timed_out": False,
    "cwd": "/workspace",
}


class _FailingObserver(RecordingObserver):
    """An observer that records each report it's handed, then raises."""

    def handle(self, report: ActivityReport) -> None:
        super().handle(report)
        raise RuntimeError(f"observer down on {report.name}")


def _observe(observer: RecordingObserver) -> None:
    """Install *observer* the way an embedding application does, after the app is built.

    ``create_app`` installs its own observer, the default for the shared app
    fixtures, so an observer installed before the app would be replaced.
    """
    activity_reporting.install_server_activity_observer(observer)


def _owned_session(db_uri: str, *, grantee: str | None = None) -> str:
    """A session Alice owns, optionally already shared read-only with *grantee*."""
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_ALICE)
    permissions.grant(_ALICE, session_id, LEVEL_OWNER)
    if grantee is not None:
        permissions.ensure_user(grantee)
        permissions.grant(grantee, session_id, LEVEL_READ)
    return session_id


async def _comment(client: httpx.AsyncClient, session_id: str) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{session_id}/comments",
        json={"path": "src/app.py", "body": "Looks good", "start_index": 0, "end_index": 5},
        headers={"X-Forwarded-Email": _ALICE},
    )


async def _change_permission(
    client: httpx.AsyncClient, session_id: str, change: str
) -> httpx.Response:
    if change == "grant":
        return await client.put(
            f"/v1/sessions/{session_id}/permissions",
            json={"user_id": _BOB, "level": LEVEL_READ},
            headers={"X-Forwarded-Email": _ALICE},
        )
    return await client.delete(
        f"/v1/sessions/{session_id}/permissions/{_BOB}",
        headers={"X-Forwarded-Email": _ALICE},
    )


def _upload(client: TestClient, session_id: str) -> httpx.Response:
    return client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("notes.txt", b"data", "text/plain")},
    )


@pytest.fixture
async def shell_client(
    runner_globals_reset: None,  # noqa: F811 — the imported fixture
    db_uri: str,
) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    """The sessions routes over a real conversation store, and one session."""
    del runner_globals_reset
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=_AGENT_ID, name="test-agent", bundle_location=f"{_AGENT_ID}/bundle"
    )
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation(agent_id=_AGENT_ID).id
    transport = httpx.ASGITransport(app=_sessions_app(store))  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        yield client, session_id


async def _shell(
    client: httpx.AsyncClient, session_id: str, *, runner_status: int = 200
) -> httpx.Response:
    payload = _SHELL_RESULT if runner_status < 400 else {"error": {"message": "refused"}}
    runner = _FakeRunnerClient(payload=payload, status_code=runner_status)
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]
    return await client.post(
        f"/v1/sessions/{session_id}/resources/environments/default/shell",
        json={"command": "echo hello"},
    )


# -- comments -------------------------------------------------------------------------


async def test_a_comment_reports_the_comment_it_stored(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _owned_session(db_uri)
    observer = RecordingObserver()
    _observe(observer)

    response = await _comment(auth_client, session_id)

    assert response.status_code == 200
    (created,) = observer.reports
    assert (created.name, created.session_id, created.http_status, created.actor_id) == (
        "comment.created",
        session_id,
        200,
        _ALICE,
    )
    assert created.result.id == response.json()["id"]
    assert created.result.body == "Looks good"
    assert created.body.body == "Looks good"


# -- permissions ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "status", "level"),
    [("grant", 200, LEVEL_READ), ("revoke", 204, None)],
)
async def test_a_permission_change_reports_the_grantee_and_level(
    auth_client: httpx.AsyncClient, db_uri: str, change: str, status: int, level: int | None
) -> None:
    session_id = _owned_session(db_uri, grantee=_BOB if change == "revoke" else None)
    observer = RecordingObserver()
    _observe(observer)

    assert (await _change_permission(auth_client, session_id, change)).status_code == status

    (changed,) = observer.reports
    assert (changed.name, changed.session_id, changed.http_status, changed.actor_id) == (
        "session.permission_changed",
        session_id,
        status,
        _ALICE,
    )
    assert changed.attributes == {"grantee": _BOB, "level": level}
    assert changed.error is None


@pytest.mark.parametrize(
    ("change", "name", "attributes"),
    [
        ("comment", "comment.created", {}),
        ("grant", "session.permission_changed", {}),
        ("revoke", "session.permission_changed", {"grantee": _BOB, "level": None}),
    ],
)
async def test_a_refused_comment_or_permission_change_reports_its_error(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    change: str,
    name: str,
    attributes: dict[str, object],
) -> None:
    # Alice holds no grant on this session.
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    observer = RecordingObserver()
    _observe(observer)

    if change == "comment":
        response = await _comment(auth_client, session_id)
    else:
        response = await _change_permission(auth_client, session_id, change)

    assert response.status_code == 404
    (refused,) = observer.reports
    assert (refused.name, refused.session_id, refused.http_status, refused.actor_id) == (
        name,
        session_id,
        404,
        _ALICE,
    )
    assert type(refused.error) is OmnigentError
    assert refused.result is None
    assert refused.attributes == attributes


# -- file uploads ---------------------------------------------------------------------


def test_an_upload_reports_the_stored_file(
    upload_client: tuple[TestClient, str],  # noqa: F811 — the imported fixture
    activity_reports: RecordingObserver,
) -> None:
    client, session_id = upload_client

    response = _upload(client, session_id)

    assert response.status_code == 201
    (uploaded,) = activity_reports.reports
    assert (uploaded.name, uploaded.session_id, uploaded.http_status, uploaded.actor_id) == (
        "file.uploaded",
        session_id,
        201,
        None,
    )
    assert uploaded.result == response.json()
    assert uploaded.attributes == {"size": 4, "content_type": "text/plain"}


def test_an_upload_the_store_refuses_reports_its_error(
    upload_client: tuple[TestClient, str],  # noqa: F811 — the imported fixture
    activity_reports: RecordingObserver,
    tmp_path: Path,
) -> None:
    client, session_id = upload_client
    # A file where the artifact root was, so the blob write fails and the upload rolls back.
    shutil.rmtree(tmp_path / "artifacts")
    (tmp_path / "artifacts").write_bytes(b"")

    response = _upload(client, session_id)

    assert response.status_code == 500
    (failed,) = activity_reports.reports
    assert (failed.name, failed.session_id, failed.result) == ("file.uploaded", session_id, None)
    assert failed.error is not None
    # The file it was storing.
    assert failed.attributes == {"size": 4, "content_type": "text/plain"}


# -- the environment shell ------------------------------------------------------------


async def test_a_shell_command_reports_its_request(
    shell_client: tuple[httpx.AsyncClient, str], activity_reports: RecordingObserver
) -> None:
    client, session_id = shell_client

    response = await _shell(client, session_id)

    assert response.status_code == 200
    (ran,) = activity_reports.reports
    assert (ran.name, ran.session_id, ran.http_status, ran.actor_id, ran.error) == (
        "shell.run",
        session_id,
        200,
        None,
        None,
    )
    assert ran.body == {"command": "echo hello"}
    assert ran.attributes == {"environment_id": "default"}


@pytest.mark.parametrize(
    ("runner_status", "error_type"),
    # A refusal the proxy raises as an HTTP exception reaches the observer as one.
    [(409, HTTPException), (404, OmnigentError)],
)
async def test_a_failed_shell_command_reports_the_error_it_raised(
    shell_client: tuple[httpx.AsyncClient, str],
    activity_reports: RecordingObserver,
    runner_status: int,
    error_type: type[Exception],
) -> None:
    client, session_id = shell_client

    response = await _shell(client, session_id, runner_status=runner_status)

    assert response.status_code == runner_status
    (failed,) = activity_reports.reports
    assert (failed.name, failed.session_id, failed.http_status) == (
        "shell.run",
        session_id,
        runner_status,
    )
    assert failed.body == {"command": "echo hello"}
    assert failed.attributes == {"environment_id": "default"}
    assert type(failed.error) is error_type


# -- an observer that raises ----------------------------------------------------------


async def test_an_observer_that_raises_never_fails_a_shell_command(
    shell_client: tuple[httpx.AsyncClient, str],
) -> None:
    client, session_id = shell_client
    observer = _FailingObserver()
    _observe(observer)

    assert (await _shell(client, session_id)).status_code == 200
    refused = await _shell(client, session_id, runner_status=409)
    assert refused.status_code == 409
    assert refused.json() == {"detail": "refused"}
    # The observer was handed both, so its exceptions were what the route survived.
    ran, refusal = observer.reports
    assert ran.error is None
    assert refusal.error is not None
