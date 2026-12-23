"""Activity reports from the comment, permission, file upload and shell routes.

Each route reports once its outcome is known, to the observer an embedding
application installs. A failure reports the status the route answered with. A
report is built, and the permission routes read their one narrow session
projection, only when an observer is installed, so with the default the routes
run the statements they always ran.
"""

from __future__ import annotations

import logging
import shutil
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

from omnigent.runtime import set_runner_router
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import (
    CommentCreated,
    FileUploaded,
    PermissionChanged,
    ServerActivity,
    SessionFacts,
    ShellCommandRun,
)
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.scheduled import session_triggers
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import recorded_statements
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


class _FailingObserver:
    """An observer whose every report raises."""

    def handle(self, activity: ServerActivity) -> None:
        raise RuntimeError(f"observer down on {activity.name}")


def _observe(observer: object) -> None:
    """Install *observer* the way an embedding application does, after the app is built.

    ``create_app`` installs its own observer, the default for the shared app
    fixtures, so an observer installed before the app would be replaced.
    """
    activity_reporting.install_server_activity_observer(observer)  # type: ignore[arg-type]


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


def _added(statements: Sequence[str], baseline: Sequence[str]) -> Counter[str]:
    """The statements *statements* ran beyond *baseline*, which it must include."""
    assert not Counter(baseline) - Counter(statements), "a statement went missing"
    return Counter(statements) - Counter(baseline)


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


async def test_a_comment_is_reported_before_its_trigger_event(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _owned_session(db_uri)
    order: list[str] = []

    class _Ordered(RecordingObserver):
        def handle(self, activity: ServerActivity) -> None:
            order.append(activity.name)
            super().handle(activity)

    def triggers_enabled() -> bool:
        # Asked first thing by the trigger notification; off, so nothing is queued.
        order.append("trigger")
        return False

    observer = _Ordered()
    _observe(observer)
    session_triggers.configure(
        SqlAlchemyScheduledTaskStore(db_uri),
        SqlAlchemyConversationStore(db_uri),
        is_enabled=triggers_enabled,
    )
    try:
        response = await _comment(auth_client, session_id)
    finally:
        session_triggers.configure(None)

    assert response.status_code == 200
    assert order == ["omnigent.comment.created", "trigger"]
    assert observer.activities == [
        CommentCreated(
            session_id=session_id,
            http_status=None,
            actor_id=_ALICE,
            comment_id=response.json()["id"],
        )
    ]


# -- permissions ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "status", "level"),
    [("grant", 200, LEVEL_READ), ("revoke", 204, None)],
)
async def test_a_permission_change_reports_from_one_narrow_read(
    auth_client: httpx.AsyncClient, db_uri: str, change: str, status: int, level: int | None
) -> None:
    grantee = _BOB if change == "revoke" else None
    # The first request warms per-process caches, so the two measured ones match.
    assert (
        await _change_permission(auth_client, _owned_session(db_uri, grantee=grantee), change)
    ).status_code == status
    default_session = _owned_session(db_uri, grantee=grantee)
    observed_session = _owned_session(db_uri, grantee=grantee)

    with recorded_statements(db_uri, own_work_only=True) as default:
        assert (
            await _change_permission(auth_client, default_session, change)
        ).status_code == status
    observer = RecordingObserver()
    _observe(observer)
    with recorded_statements(db_uri, own_work_only=True) as observed:
        assert (
            await _change_permission(auth_client, observed_session, change)
        ).status_code == status
    store = SqlAlchemyConversationStore(db_uri)
    with recorded_statements(db_uri) as projection:
        store.get_activity_facts(observed_session)

    # The default adds nothing; an observer adds exactly one narrow read.
    assert _added(observed, default) == Counter(projection)
    assert projection
    assert not any("session_state" in statement.lower() for statement in projection)
    conv = store.get_conversation(observed_session)
    assert conv is not None
    assert observer.activities == [
        PermissionChanged(
            session_id=observed_session,
            http_status=status,
            actor_id=_ALICE,
            session=SessionFacts.of(conv),
            level=level,
            revoked=change == "revoke",
        )
    ]


# -- file uploads ---------------------------------------------------------------------


def test_an_upload_reports_the_stored_file(
    upload_client: tuple[TestClient, str],  # noqa: F811 — the imported fixture
    activity_reports: RecordingObserver,
) -> None:
    client, session_id = upload_client

    response = _upload(client, session_id)

    assert response.status_code == 201
    assert activity_reports.activities == [
        FileUploaded(
            session_id=session_id,
            http_status=201,
            actor_id=None,
            file_id=response.json()["id"],
            size_bytes=4,
            content_type="text/plain",
        )
    ]


def test_an_upload_the_store_refuses_reports_its_real_status(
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
    assert activity_reports.activities == [
        FileUploaded(
            session_id=session_id,
            http_status=500,
            actor_id=None,
            file_id=None,
            size_bytes=4,
            content_type="text/plain",
            succeeded=False,
            failure_kind="omnigent_error",
        )
    ]


@pytest.mark.parametrize("stored", [True, False])
async def test_an_initial_input_upload_reports_with_its_session_create(
    db_uri: str, tmp_path: Path, activity_reports: RecordingObserver, stored: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    uploads: list[Callable[[Request, str, UploadFile], Awaitable[dict[str, Any]]]] = []
    app = _sessions_app(
        store,
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        register_initial_file_upload=uploads.append,
    )

    @app.post("/initial-files/{session_id}")
    async def initial_file(request: Request, session_id: str) -> dict[str, Any]:
        # The session create route hands each initial file to the registered upload.
        file = (await request.form())["file"]
        assert isinstance(file, UploadFile)
        return await uploads[0](request, session_id, file)

    if not stored:
        shutil.rmtree(tmp_path / "artifacts")
        (tmp_path / "artifacts").write_bytes(b"")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        response = await client.post(
            f"/initial-files/{session_id}",
            files={"file": ("notes.txt", b"data", "text/plain")},
        )

    assert response.status_code == (200 if stored else 500)
    # Its own status is the create's, so a stored initial file reports none.
    assert activity_reports.activities == [
        FileUploaded(
            session_id=session_id,
            http_status=None if stored else 500,
            actor_id=None,
            file_id=response.json()["id"] if stored else None,
            size_bytes=4,
            content_type="text/plain",
            with_session_create=True,
            succeeded=stored,
            failure_kind=None if stored else "omnigent_error",
        )
    ]


# -- the environment shell ------------------------------------------------------------


async def test_a_shell_command_reports_its_length(
    shell_client: tuple[httpx.AsyncClient, str], activity_reports: RecordingObserver
) -> None:
    client, session_id = shell_client

    response = await _shell(client, session_id)

    assert response.status_code == 200
    assert activity_reports.activities == [
        ShellCommandRun(
            session_id=session_id,
            http_status=200,
            actor_id=None,
            environment_id="default",
            command_length=len("echo hello"),
        )
    ]


@pytest.mark.parametrize(
    ("runner_status", "failure_kind"),
    # A refusal the proxy raises as an HTTP exception keeps its own status, not 500.
    [(409, "http_exception"), (404, "omnigent_error")],
)
async def test_a_failed_shell_command_reports_the_status_it_answered(
    shell_client: tuple[httpx.AsyncClient, str],
    activity_reports: RecordingObserver,
    runner_status: int,
    failure_kind: str,
) -> None:
    client, session_id = shell_client

    response = await _shell(client, session_id, runner_status=runner_status)

    assert response.status_code == runner_status
    assert activity_reports.activities == [
        ShellCommandRun(
            session_id=session_id,
            http_status=runner_status,
            actor_id=None,
            environment_id="default",
            command_length=len("echo hello"),
            succeeded=False,
            failure_kind=failure_kind,
        )
    ]


# -- an observer that raises ----------------------------------------------------------


async def test_an_observer_that_raises_never_fails_a_comment_or_permission_change(
    auth_client: httpx.AsyncClient, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = _owned_session(db_uri)
    _observe(_FailingObserver())

    with caplog.at_level(logging.WARNING, logger=activity_reporting.__name__):
        assert (await _comment(auth_client, session_id)).status_code == 200
        assert (await _change_permission(auth_client, session_id, "grant")).status_code == 200
        assert (await _change_permission(auth_client, session_id, "revoke")).status_code == 204

    assert SqlAlchemyPermissionStore(db_uri).get(_BOB, session_id) is None
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == activity_reporting.__name__
    ] == [
        "server activity observer failed on omnigent.comment.created",
        "server activity observer failed on omnigent.session.permission_changed",
        "server activity observer failed on omnigent.session.permission_changed",
    ]


def test_an_observer_that_raises_never_fails_an_upload(
    upload_client: tuple[TestClient, str],  # noqa: F811 — the imported fixture
    tmp_path: Path,
) -> None:
    client, session_id = upload_client
    _observe(_FailingObserver())

    assert _upload(client, session_id).status_code == 201
    shutil.rmtree(tmp_path / "artifacts")
    (tmp_path / "artifacts").write_bytes(b"")
    refused = _upload(client, session_id)
    # The upload's own failure reaches the client, not the observer's.
    assert refused.status_code == 500
    assert refused.json()["error"]["message"] == "Failed to upload file. Please try again."


async def test_an_observer_that_raises_never_fails_a_shell_command(
    shell_client: tuple[httpx.AsyncClient, str],
) -> None:
    client, session_id = shell_client
    _observe(_FailingObserver())

    assert (await _shell(client, session_id)).status_code == 200
    refused = await _shell(client, session_id, runner_status=409)
    assert refused.status_code == 409
    assert refused.json() == {"detail": "refused"}


# -- the default ----------------------------------------------------------------------


async def test_with_the_default_a_comment_runs_the_statements_it_runs_observed(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    # Warm per-process caches first, so the two measured comments match.
    assert (await _comment(auth_client, _owned_session(db_uri))).status_code == 200
    default_session, observed_session = _owned_session(db_uri), _owned_session(db_uri)

    with recorded_statements(db_uri, own_work_only=True) as default:
        assert (await _comment(auth_client, default_session)).status_code == 200
    _observe(RecordingObserver())
    with recorded_statements(db_uri, own_work_only=True) as observed:
        assert (await _comment(auth_client, observed_session)).status_code == 200

    assert default
    assert _added(observed, default) == Counter()


def test_with_the_default_an_upload_runs_the_statements_it_runs_observed(
    upload_client: tuple[TestClient, str],  # noqa: F811 — the imported fixture
    db_uri: str,
) -> None:
    client, session_id = upload_client
    assert _upload(client, session_id).status_code == 201

    with recorded_statements(db_uri) as default:
        assert _upload(client, session_id).status_code == 201
    _observe(RecordingObserver())
    with recorded_statements(db_uri) as observed:
        assert _upload(client, session_id).status_code == 201

    assert default
    assert _added(observed, default) == Counter()


async def test_with_the_default_a_shell_command_runs_the_statements_it_runs_observed(
    shell_client: tuple[httpx.AsyncClient, str], db_uri: str
) -> None:
    client, session_id = shell_client
    assert (await _shell(client, session_id)).status_code == 200

    with recorded_statements(db_uri, own_work_only=True) as default:
        assert (await _shell(client, session_id)).status_code == 200
    _observe(RecordingObserver())
    with recorded_statements(db_uri, own_work_only=True) as observed:
        assert (await _shell(client, session_id)).status_code == 200

    assert default
    assert _added(observed, default) == Counter()
