"""Project-aware session creation defaults and consistency boundaries."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic.version import version_short

from omnigent.db.utils import builtin_agent_id
from omnigent.errors import OmnigentError
from omnigent.harnesses.claude_native import main as claude_native
from omnigent.harnesses.codex_native import main as codex_native
from omnigent.native._native_supersession import clear_replacement_create_body
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes._session_create_validation import (
    resolve_project_session_create,
)
from omnigent.server.routes.sessions import routes_core
from omnigent.server.schemas import (
    ProjectSessionCreateRequest,
    SessionCreateRequest,
    SessionResponse,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import build_agent_bundle

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
BOB = "bob@example.com"
CUSTOM_AGENT_ID = "187b7cb7ac30abf4debfaa578d052ec6"
OTHER_AGENT_ID = "287b7cb7ac30abf4debfaa578d052ec6"
BUILTIN_AGENT_NAME = "generic-builtin"
BUILTIN_AGENT_ID = builtin_agent_id(BUILTIN_AGENT_NAME)


@pytest.fixture()
def project_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path, request: pytest.FixtureRequest
) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent_store.create(CUSTOM_AGENT_ID, "project-custom", f"{CUSTOM_AGENT_ID}/bundle")
    agent_store.create(OTHER_AGENT_ID, "explicit-custom", f"{OTHER_AGENT_ID}/bundle")
    agent_store.create(
        BUILTIN_AGENT_ID,
        BUILTIN_AGENT_NAME,
        f"{BUILTIN_AGENT_ID}/bundle",
    )
    return create_app(
        agent_store=agent_store,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        # An indirect parameter supplies the server config, e.g. a family cap.
        server_config=getattr(request, "param", None),
    )


@pytest_asyncio.fixture()
async def project_create_client(project_create_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=project_create_app), base_url="http://test"
    ) as client:
        yield client


def _headers(user: str = ALICE) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


async def _project(
    client: httpx.AsyncClient, config: dict[str, object], *, user: str = ALICE
) -> str:
    response = await client.post(
        "/v1/projects",
        json={"name": f"project-{user}", "config": config},
        headers=_headers(user),
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def test_omitted_values_are_filled_and_membership_is_immediate(
    project_create_client: httpx.AsyncClient,
) -> None:
    project_id = await _project(
        project_create_client,
        {"agent_id": CUSTOM_AGENT_ID, "workspace": "/work/project"},
    )
    response = await project_create_client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_headers()
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["agent_id"] == CUSTOM_AGENT_ID
    assert body["workspace"] == "/work/project"
    assert body["project_id"] == project_id


@pytest.mark.parametrize("project_create_app", [{"max_session_family_members": 3}], indirect=True)
async def test_server_config_sets_the_session_family_cap(
    project_create_client: httpx.AsyncClient,
) -> None:
    client = project_create_client
    project_id = await _project(client, {"agent_id": CUSTOM_AGENT_ID})
    created = await client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_headers()
    )
    assert created.status_code == 201, created.text
    body = {"agent_id": CUSTOM_AGENT_ID, "sibling_source_id": created.json()["id"]}
    for _ in range(2):
        admitted = await client.post("/v1/sessions", json=body, headers=_headers())
        assert admitted.status_code == 201, admitted.text
    refused = await client.post("/v1/sessions", json=body, headers=_headers())
    assert refused.status_code == 400, refused.text
    assert "Session family full: 3 sessions" in refused.text


@pytest.mark.parametrize("archived_workers", [False, True], ids=["all-live", "archived"])
async def test_full_session_family_reuses_archived_workers(
    project_create_client: httpx.AsyncClient,
    db_uri: str,
    archived_workers: bool,
) -> None:
    # Admission spans concurrent requests; detached workers must remain readable in the archive.
    import asyncio

    from omnigent.stores.conversation_store import (
        ARCHIVED_AT_LABEL_KEY,
        MAX_SESSION_FAMILY_MEMBERS,
        family_pinned_label_key,
    )

    client = project_create_client
    project_id = await _project(client, {"agent_id": CUSTOM_AGENT_ID})
    created = await client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_headers()
    )
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    workers = []
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
        worker = store.create_conversation(agent_id=CUSTOM_AGENT_ID)
        store.add_new_sibling(source_id, worker.id, user_id=ALICE)
        workers.append(worker.id)
    body = {"agent_id": CUSTOM_AGENT_ID, "sibling_source_id": source_id}
    if not archived_workers:
        refused = await client.post("/v1/sessions", json=body, headers=_headers())
        assert refused.status_code == 400, refused.text
        assert "Archive finished sessions" in refused.text
        assert len(store.get_session_family(source_id)) == MAX_SESSION_FAMILY_MEMBERS
        return

    store.set_family_pin(source_id, "123", user_id=ALICE)
    store.set_family_pin(source_id, "456", user_id=BOB)
    # Creation order differs from archive order; labels survive later session updates.
    newer, oldest = workers[:2]
    permissions = SqlAlchemyPermissionStore(db_uri)
    for worker_id, stamp in ((newer, "200"), (oldest, "100")):
        permissions.grant(ALICE, worker_id, LEVEL_OWNER)
        permissions.grant(BOB, worker_id, LEVEL_READ)
        shared = await client.get(f"/v1/sessions/{worker_id}", headers=_headers(BOB))
        assert shared.status_code == 200, shared.text
        store.update_conversation(worker_id, archived=True)
        store.set_labels(worker_id, {ARCHIVED_AT_LABEL_KEY: stamp})
    admitted = await client.post("/v1/sessions", json=body, headers=_headers())
    assert admitted.status_code == 201, admitted.text
    members = {member.id for member in store.get_session_family(source_id)}
    assert len(members) == MAX_SESSION_FAMILY_MEMBERS
    assert oldest not in members and newer in members and admitted.json()["id"] in members

    # Only one archived slot remains when two independent requests race for room.
    outcomes = await asyncio.gather(
        *(client.post("/v1/sessions", json=body, headers=_headers()) for _ in range(2))
    )
    assert sorted(response.status_code for response in outcomes) == [201, 400]
    members = {member.id for member in store.get_session_family(source_id)}
    assert len(members) == MAX_SESSION_FAMILY_MEMBERS
    assert newer not in members
    for worker_id in (oldest, newer):
        # HTTP reads use the same permission path after family membership is removed.
        store_row = store.get_conversation(worker_id)
        assert store_row is not None and store_row.archived and store_row.family_id is None
        assert store_row.project_id == project_id
        assert family_pinned_label_key(ALICE) not in store_row.labels
        assert store_row.labels[family_pinned_label_key(BOB)] == "456"
        for user in (ALICE, BOB):
            readable = await client.get(f"/v1/sessions/{worker_id}", headers=_headers(user))
            assert readable.status_code == 200, readable.text
            assert readable.json()["archived"] is True
    for user in (ALICE, BOB):
        archive = await client.get(
            "/v1/sessions", params={"visibility": "archived"}, headers=_headers(user)
        )
        assert archive.status_code == 200, archive.text
        assert {oldest, newer} <= {row["id"] for row in archive.json()["data"]}


@pytest.mark.parametrize("precheck", [True, False], ids=["precheck", "join-only"])
async def test_full_session_family_refusal_with_and_without_the_precheck(
    project_create_app: FastAPI,
    project_create_client: httpx.AsyncClient,
    db_uri: str,
    precheck: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With the precheck a full family is refused before anything is stored; without it
    # the create runs no precheck query and is refused by the family join, as before.
    import sqlalchemy as sa

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS
    from tests._helpers.statements import is_write_statement

    project_create_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "sibling_room_precheck" if precheck else "-sibling_room_precheck"}
    )
    client = project_create_client
    created = await client.post(
        "/v1/sessions", json={"agent_id": CUSTOM_AGENT_ID}, headers=_headers()
    )
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
        worker = store.create_conversation(agent_id=CUSTOM_AGENT_ID)
        store.add_new_sibling(source_id, worker.id, user_id=ALICE)
    family = {member.id for member in store.get_session_family(source_id)}
    executed, in_check = _record_precheck_scope(monkeypatch)

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        executed.append((statement, current_query_name(), getattr(in_check, "on", False)))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        refused = await client.post(
            "/v1/sessions",
            json={"agent_id": CUSTOM_AGENT_ID, "sibling_source_id": source_id},
            headers=_headers(),
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"].startswith("Session family full")
    assert {member.id for member in store.get_session_family(source_id)} == family
    precheck_reads = [
        name
        for _, name, _ in executed
        if name and name.rsplit(".", 1)[-1] in {"count_sibling_family", "check_sibling_room"}
    ]
    writes = [statement for statement, _, _ in executed if is_write_statement(statement)]
    if precheck:
        assert precheck_reads
        # The source lookup reads metadata only, never the source's labels.
        in_precheck = [statement for statement, _, scoped in executed if scoped]
        assert in_precheck
        assert not [st for st in in_precheck if "conversation_labels" in st], in_precheck
        # Only the family lock row is upserted, in the check's rolled-back transaction.
        stored = [
            w for w in writes if not w.lstrip().upper().startswith("INSERT INTO PREFERENCES")
        ]
        assert not stored, stored
    else:
        assert not precheck_reads, precheck_reads
        # The join refuses after the insert, and the create's undo deletes the session.
        assert any(statement.lstrip().upper().startswith("INSERT") for statement in writes)


@pytest.mark.parametrize(
    "project_create_app", [{"max_session_family_members": 300}], indirect=True
)
async def test_configured_family_cap_waits_for_live_rollout_flag(
    project_create_app: FastAPI,
    project_create_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.server.feature_flags import large_session_families_enabled, resolve_feature_flags
    from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS, sqlalchemy_store

    project_create_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "sibling_room_precheck"}
    )
    created = await project_create_client.post(
        "/v1/sessions", json={"agent_id": CUSTOM_AGENT_ID}, headers=_headers()
    )
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.large_session_families_enabled = large_session_families_enabled
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
        worker = store.create_conversation(agent_id=CUSTOM_AGENT_ID)
        store.add_new_sibling(source_id, worker.id, user_id=ALICE)

    sibling = {"agent_id": CUSTOM_AGENT_ID, "sibling_source_id": source_id}
    refused = await project_create_client.post("/v1/sessions", json=sibling, headers=_headers())
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"].startswith("Session family full: 100 sessions")
    assert len(store.get_session_family(source_id)) == MAX_SESSION_FAMILY_MEMBERS

    project_create_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "sibling_room_precheck,large_session_families"}
    )
    admitted = await project_create_client.post("/v1/sessions", json=sibling, headers=_headers())
    assert admitted.status_code == 201, admitted.text
    assert len(store.get_session_family(source_id)) == MAX_SESSION_FAMILY_MEMBERS + 1

    # A replica with the previous 100-member reader returns a conflict for this family.
    monkeypatch.setattr(sqlalchemy_store, "SESSION_FAMILY_MEMBERS_CEILING", 100)
    with pytest.raises(OmnigentError, match="Session family is too large"):
        store.get_session_family(source_id)


def _record_precheck_scope(monkeypatch: pytest.MonkeyPatch):
    """Mark the statements the precheck itself runs, on whichever thread runs it."""
    import threading

    in_check = threading.local()
    precheck = SqlAlchemyConversationStore.check_sibling_room

    def scoped(self: SqlAlchemyConversationStore, source_id: str) -> None:
        in_check.on = True
        try:
            precheck(self, source_id)
        finally:
            in_check.on = False

    monkeypatch.setattr(SqlAlchemyConversationStore, "check_sibling_room", scoped)
    executed: list[tuple[str, str | None, bool]] = []
    return executed, in_check


async def test_sibling_create_precheck_adds_only_its_own_reads(
    project_create_app: FastAPI,
    project_create_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A successful sibling create with the precheck runs exactly what it runs without it,
    # plus the precheck's reads of a family with room: no extra writes or commits.
    import sqlalchemy as sa

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.server.feature_flags import resolve_feature_flags
    from tests._helpers.statements import is_write_statement

    client = project_create_client
    created = await client.post(
        "/v1/sessions", json={"agent_id": CUSTOM_AGENT_ID}, headers=_headers()
    )
    assert created.status_code == 201, created.text
    body = {"agent_id": CUSTOM_AGENT_ID, "sibling_source_id": created.json()["id"]}
    executed, in_check = _record_precheck_scope(monkeypatch)

    commits: list[bool] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if not statement.lstrip().upper().startswith("PRAGMA"):
            executed.append((statement, current_query_name(), getattr(in_check, "on", False)))

    def record_commit(_conn: object) -> None:
        commits.append(getattr(in_check, "on", False))

    async def create(precheck: bool) -> tuple[list[tuple[str, str | None, bool]], list[bool]]:
        project_create_app.state.feature_flags = resolve_feature_flags(
            {
                "OMNIGENT_FEATURES": "sibling_room_precheck"
                if precheck
                else "-sibling_room_precheck"
            }
        )
        executed.clear()
        commits.clear()
        engine = get_or_create_engine(db_uri)
        sa.event.listen(engine, "before_cursor_execute", record)
        sa.event.listen(engine, "commit", record_commit)
        try:
            response = await client.post("/v1/sessions", json=body, headers=_headers())
        finally:
            sa.event.remove(engine, "before_cursor_execute", record)
            sa.event.remove(engine, "commit", record_commit)
        assert response.status_code == 201, response.text
        return list(executed), list(commits)

    await create(precheck=False)  # warm caches the first sibling create fills
    off, off_commits = await create(precheck=False)
    on, on_commits = await create(precheck=True)
    off_again, _ = await create(precheck=False)
    assert len(off) == len(off_again)
    assert off_commits, "the create commits its session"
    precheck = [statement for statement, _, scoped in on if scoped]
    assert len(precheck) == 3, precheck
    assert not [statement for statement in precheck if is_write_statement(statement)]
    assert len(on) == len(off) + len(precheck)
    writes = [statement for statement, _, _ in on if is_write_statement(statement)]
    assert len(writes) == len(
        [statement for statement, _, _ in off if is_write_statement(statement)]
    )
    # The precheck commits nothing, and the create commits as often as without it.
    assert not any(on_commits), on_commits
    assert len(on_commits) == len(off_commits), (on_commits, off_commits)


async def test_explicit_values_are_not_overridden(
    project_create_client: httpx.AsyncClient,
) -> None:
    project_id = await _project(
        project_create_client,
        {"agent_id": CUSTOM_AGENT_ID, "workspace": "/work/project"},
    )
    response = await project_create_client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "agent_id": OTHER_AGENT_ID,
            "workspace": "/work/project/subdir",
        },
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == OTHER_AGENT_ID
    assert response.json()["workspace"] == "/work/project/subdir"


async def test_explicit_null_is_not_defaulted(
    project_create_client: httpx.AsyncClient,
) -> None:
    project_id = await _project(project_create_client, {"agent_id": CUSTOM_AGENT_ID})
    response = await project_create_client.post(
        "/v1/sessions",
        json={"project_id": project_id, "agent_id": None},
        headers=_headers(),
    )
    assert response.status_code == 400
    assert "agent_id is required" in response.text


async def test_unknown_and_unowned_project_are_404(
    project_create_client: httpx.AsyncClient,
) -> None:
    bob_project = await _project(project_create_client, {"agent_id": CUSTOM_AGENT_ID}, user=BOB)
    for project_id in ("0" * 32, bob_project):
        response = await project_create_client.post(
            "/v1/sessions",
            json={"project_id": project_id},
            headers=_headers(),
        )
        assert response.status_code == 404
        assert "Project not found" in response.text


async def test_workspace_outside_configured_root_is_allowed_silently(
    project_create_client: httpx.AsyncClient,
) -> None:
    """A per-session working directory outside the project root is a deliberate
    choice — the session is created with no warning surfaced."""
    project_id = await _project(
        project_create_client,
        {"agent_id": CUSTOM_AGENT_ID, "workspace": "/work/project"},
    )
    payload = {
        "project_id": project_id,
        "agent_id": CUSTOM_AGENT_ID,
        "workspace": "/work/other",
    }
    response = await project_create_client.post("/v1/sessions", json=payload, headers=_headers())
    assert response.status_code == 201, response.text
    assert "warnings" not in response.json()


@pytest.mark.parametrize("agent_id", [BUILTIN_AGENT_ID, OTHER_AGENT_ID])
async def test_explicit_agent_differing_from_pin_is_allowed_silently(
    project_create_client: httpx.AsyncClient,
    agent_id: str,
) -> None:
    """An explicit agent differing from the project's pin (builtin or custom)
    binds as requested and surfaces no warning."""
    project_id = await _project(project_create_client, {"agent_id": CUSTOM_AGENT_ID})
    response = await project_create_client.post(
        "/v1/sessions",
        json={"project_id": project_id, "agent_id": agent_id},
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == agent_id
    assert "warnings" not in response.json()


async def test_fork_of_mismatched_session_stays_clean(
    project_create_client: httpx.AsyncClient,
) -> None:
    """Forking a session whose agent differs from its project files into the
    same project and surfaces no warning."""
    project_id = await _project(project_create_client, {"agent_id": CUSTOM_AGENT_ID})
    created = await project_create_client.post(
        "/v1/sessions", json={"agent_id": BUILTIN_AGENT_ID}, headers=_headers()
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    moved = await project_create_client.patch(
        f"/v1/sessions/{session_id}",
        json={"project_id": project_id},
        headers=_headers(),
    )
    assert moved.status_code == 200, moved.text
    fork = await project_create_client.post(
        f"/v1/sessions/{session_id}/fork", json={}, headers=_headers()
    )
    assert fork.status_code == 201, fork.text
    body = fork.json()
    assert "warnings" not in body
    assert body["project_id"] == project_id


async def test_without_project_id_response_is_unchanged(
    project_create_client: httpx.AsyncClient,
) -> None:
    response = await project_create_client.post(
        "/v1/sessions", json={"agent_id": CUSTOM_AGENT_ID}, headers=_headers()
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert "warnings" not in body
    # Full response round-trip pins the legacy response projection rather than
    # checking only the fields touched by this feature.
    assert body == SessionResponse.model_validate(body).model_dump(mode="json")


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, {"type": "missing", "loc": ["agent_id"], "msg": "Field required"}),
        (
            {"agent_id": None},
            {
                "type": "string_type",
                "loc": ["agent_id"],
                "msg": "Input should be a valid string",
            },
        ),
    ],
)
async def test_without_project_id_retains_legacy_agent_validation_detail(
    project_create_client: httpx.AsyncClient,
    payload: dict[str, object],
    expected: dict[str, object],
) -> None:
    response = await project_create_client.post("/v1/sessions", json=payload, headers=_headers())
    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert {key: error[key] for key in ("type", "loc", "msg")} == expected
    assert "agent_id" in SessionCreateRequest.model_json_schema()["required"]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"project_id": None}, {"type": "missing", "loc": ["agent_id"], "msg": "Field required"}),
        (
            {"project_id": None, "agent_id": None},
            {
                "type": "string_type",
                "loc": ["agent_id"],
                "msg": "Input should be a valid string",
            },
        ),
    ],
)
async def test_null_project_id_matches_key_absent_422(
    project_create_client: httpx.AsyncClient,
    payload: dict[str, object],
    expected: dict[str, object],
) -> None:
    """A null project_id body keeps the legacy 422 contract identical.

    Only the ``input`` echo may differ between the two responses: a
    missing-field error echoes the raw request body verbatim, exactly as the
    legacy shape did for the same body.
    """
    key_absent = {key: value for key, value in payload.items() if key != "project_id"}
    absent_response = await project_create_client.post(
        "/v1/sessions", json=key_absent, headers=_headers()
    )
    null_response = await project_create_client.post(
        "/v1/sessions", json=payload, headers=_headers()
    )
    assert absent_response.status_code == 422
    assert null_response.status_code == 422

    def _without_input(detail: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{key: value for key, value in error.items() if key != "input"} for error in detail]

    assert _without_input(null_response.json()["detail"]) == _without_input(
        absent_response.json()["detail"]
    )
    error = null_response.json()["detail"][0]
    assert {key: error[key] for key in ("type", "loc", "msg")} == expected
    # The missing-field echo carries the raw body, matching the legacy shape.
    assert error["input"] == (payload if expected["type"] == "missing" else None)


async def test_null_project_id_with_valid_agent_matches_key_absent_create(
    project_create_client: httpx.AsyncClient,
) -> None:
    """A null project_id create behaves exactly like one without the key."""
    absent_response = await project_create_client.post(
        "/v1/sessions", json={"agent_id": CUSTOM_AGENT_ID}, headers=_headers()
    )
    null_response = await project_create_client.post(
        "/v1/sessions",
        json={"project_id": None, "agent_id": CUSTOM_AGENT_ID},
        headers=_headers(),
    )
    assert absent_response.status_code == 201, absent_response.text
    assert null_response.status_code == 201, null_response.text
    body = null_response.json()
    assert "warnings" not in body
    assert body["project_id"] is None
    volatile = {"id", "created_at", "updated_at", "root_conversation_id"}
    assert {key: value for key, value in body.items() if key not in volatile} == {
        key: value for key, value in absent_response.json().items() if key not in volatile
    }


@pytest.mark.parametrize(
    ("raw_body", "input_value"),
    [("null", None), ("5", 5), ('"project_id"', "project_id")],
)
async def test_non_object_json_retains_exact_legacy_422(
    project_create_client: httpx.AsyncClient,
    raw_body: str,
    input_value: object,
) -> None:
    response = await project_create_client.post(
        "/v1/sessions",
        content=raw_body,
        headers={**_headers(), "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["detail"] == [
        {
            "type": "model_type",
            "loc": [],
            "msg": "Input should be a valid dictionary or instance of SessionCreateRequest",
            "input": input_value,
            "url": f"https://errors.pydantic.dev/{version_short()}/v/model_type",
        }
    ]


async def test_legacy_multi_error_order_starts_with_agent_id(
    project_create_client: httpx.AsyncClient,
) -> None:
    response = await project_create_client.post(
        "/v1/sessions",
        json={"agent_id": None, "labels": "not-a-dict"},
        headers=_headers(),
    )
    assert response.status_code == 422
    projected = [
        {key: error[key] for key in ("type", "loc", "msg")} for error in response.json()["detail"]
    ]
    assert projected == [
        {
            "type": "string_type",
            "loc": ["agent_id"],
            "msg": "Input should be a valid string",
        },
        {
            "type": "dict_type",
            "loc": ["labels"],
            "msg": "Input should be a valid dictionary",
        },
    ]


@pytest.mark.parametrize(
    "config_field",
    [
        ("workspace", 123),
        ("git", "yes"),
        # The proactive-agent guard reads agent_id only after it validates.
        ("agent_id", 123),
        ("agent_id", ["not", "an", "id"]),
        ("agent_id", {"id": "x"}),
    ],
)
async def test_malformed_project_config_is_structured_400(
    project_create_client: httpx.AsyncClient,
    config_field: tuple[str, object],
) -> None:
    field, value = config_field
    project_id = await _project(
        project_create_client,
        {"agent_id": CUSTOM_AGENT_ID, field: value},
    )
    response = await project_create_client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_headers()
    )
    assert response.status_code == 400
    assert f"Invalid project config field '{field}'" in response.text


async def test_explicit_null_workspace_is_not_defaulted(
    project_create_client: httpx.AsyncClient,
) -> None:
    project_id = await _project(
        project_create_client,
        {"agent_id": CUSTOM_AGENT_ID, "workspace": "/work/project"},
    )
    response = await project_create_client.post(
        "/v1/sessions",
        json={"project_id": project_id, "workspace": None},
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    assert response.json()["workspace"] is None


async def test_git_default_fill_with_differing_workspace(db_uri: str) -> None:
    project_store = SqlAlchemyProjectStore(db_uri)
    project = project_store.create(
        "487b7cb7ac30abf4debfaa578d052ec6",
        "git-defaults",
        ALICE,
        {
            "agent_id": CUSTOM_AGENT_ID,
            "workspace": "/work/project",
            "git": {"branch_name": "feature/project"},
        },
    )
    resolved = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(
            project_id=project.id,
            host_id="host_abc",
            workspace="/work/other",
        ),
        user_id=ALICE,
        project_store=project_store,
    )
    # The omitted git block is default-filled from config; an explicit workspace
    # outside the project root is a deliberate choice and is left untouched.
    assert resolved.body.git is not None
    assert resolved.body.git.branch_name == "feature/project"
    assert resolved.body.workspace == "/work/other"


async def test_native_clear_replacement_body_suppresses_workspace_and_git_defaults(
    db_uri: str,
) -> None:
    project_store = SqlAlchemyProjectStore(db_uri)
    project = project_store.create(
        "587b7cb7ac30abf4debfaa578d052ec6",
        "clear-replacement",
        ALICE,
        {
            "agent_id": CUSTOM_AGENT_ID,
            "workspace": "/work/project",
            "git": {"branch_name": "feature/project"},
        },
    )
    body = clear_replacement_create_body(
        {"title": "Fix login", "project_id": project.id},
        agent_id=CUSTOM_AGENT_ID,
        labels={},
    )
    resolved = await resolve_project_session_create(
        body=ProjectSessionCreateRequest.model_validate(body),
        user_id=ALICE,
        project_store=project_store,
    )
    # Without host_id, a default-filled git block would reject the create with a 400.
    assert resolved.project_id == project.id
    assert resolved.body.workspace is None
    assert resolved.body.git is None


@pytest.mark.parametrize("git_defaults", [None, {"branch_name": "project-default"}])
@pytest.mark.parametrize("explicit_git", [False, True])
async def test_multipart_create_defaults_workspace_and_files_atomically(
    project_create_client: httpx.AsyncClient,
    git_defaults,
    explicit_git: bool,
) -> None:
    project_id = await _project(
        project_create_client, {"workspace": "/work/upload", "git": git_defaults}
    )
    response = await project_create_client.post(
        "/v1/sessions",
        data={
            "metadata": json.dumps(
                {"project_id": project_id, **({"git": None} if explicit_git else {})}
            )
        },
        files={
            "bundle": (
                "agent.tar.gz",
                build_agent_bundle(name="project-upload"),
                "application/gzip",
            )
        },
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    session = await project_create_client.get(
        f"/v1/sessions/{response.json()['session_id']}", headers=_headers()
    )
    assert session.status_code == 200, session.text
    assert session.json()["workspace"] == "/work/upload"
    assert session.json()["project_id"] == project_id


@pytest.mark.parametrize(
    "create_native_session",
    [claude_native._create_claude_session, codex_native._create_codex_session],
)
async def test_native_cli_create_files_the_session_without_folder_defaults(
    project_create_client: httpx.AsyncClient, create_native_session
) -> None:
    project_id = await _project(
        project_create_client,
        {"workspace": "/work/project", "git": {"branch_name": "project-default"}},
    )
    project_create_client.headers.update(_headers())

    session_id = await create_native_session(
        project_create_client,
        build_agent_bundle(name="native-cli-launch"),
        bridge_id=None,
        project_id=project_id,
    )

    session = await project_create_client.get(f"/v1/sessions/{session_id}")
    assert session.status_code == 200, session.text
    assert session.json()["project_id"] == project_id
    # The CLI's launch directory, not the project's saved folder or branch, is used.
    assert session.json()["workspace"] is None
    assert session.json().get("git") is None


async def test_multipart_malformed_project_config_is_structured_400(
    project_create_client: httpx.AsyncClient,
) -> None:
    project_id = await _project(project_create_client, {"workspace": 123})
    response = await project_create_client.post(
        "/v1/sessions",
        data={"metadata": f'{{"project_id":"{project_id}"}}'},
        files={
            "bundle": (
                "agent.tar.gz",
                build_agent_bundle(name="malformed-project-upload"),
                "application/gzip",
            )
        },
        headers=_headers(),
    )
    assert response.status_code == 400
    assert "Invalid project config field 'workspace'" in response.text


async def test_shared_chokepoint_is_reusable_by_non_route_creators(
    db_uri: str,
) -> None:
    """Non-route creators can pass their create body through the same resolver."""
    project_store = SqlAlchemyProjectStore(db_uri)
    project = project_store.create(
        "387b7cb7ac30abf4debfaa578d052ec6",
        "scheduled",
        ALICE,
        {"agent_id": CUSTOM_AGENT_ID, "workspace": "/scheduled"},
    )
    resolved = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(project_id=project.id),
        user_id=ALICE,
        project_store=project_store,
    )
    assert resolved.body.agent_id == CUSTOM_AGENT_ID
    assert resolved.body.workspace == "/scheduled"


async def test_a_project_default_cannot_bind_the_proactive_agent(
    project_create_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The hidden agent runs only on its schedule, whichever way a create names it."""
    from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID

    # Seeded at boot, so a create that names it would otherwise find it.
    SqlAlchemyAgentStore(db_uri).create(
        PROACTIVE_AGENT_ID, "proactive", f"{CUSTOM_AGENT_ID}/bundle"
    )
    project_id = await _project(
        project_create_client, {"agent_id": PROACTIVE_AGENT_ID, "workspace": "/work/project"}
    )
    response = await project_create_client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_headers()
    )
    assert response.status_code == 400, response.text
    assert "built-in schedule" in response.text
    listed = await project_create_client.get("/v1/sessions", headers=_headers())
    assert listed.json()["data"] == []
    # Uploads and imports resolve project defaults through the same chokepoint.
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    with pytest.raises(OmnigentError, match="built-in schedule"):
        await resolve_project_session_create(
            body=ProjectSessionCreateRequest(project_id=project_id),
            user_id=ALICE,
            project_store=SqlAlchemyProjectStore(db_uri),
        )


def _import_payload(external_session_id: str, **extra: object) -> dict[str, object]:
    return {
        "source": "claude",
        "external_session_id": external_session_id,
        "items": [
            {
                "type": "message",
                "response_id": "claude:turn-1",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                },
            }
        ],
        **extra,
    }


def _seed_claude_import_agent(db_uri: str) -> None:
    SqlAlchemyAgentStore(db_uri).create(
        builtin_agent_id("claude-native-ui"),
        name="claude-native-ui",
        bundle_location="builtin://claude-native-ui",
    )


async def test_import_with_project_defaults_workspace_and_files_session(
    project_create_client: httpx.AsyncClient,
    project_create_app: FastAPI,
    db_uri: str,
) -> None:
    """An import naming a project consumes the resolver's decisions for real."""
    _seed_claude_import_agent(db_uri)
    project_id = await _project(project_create_client, {"workspace": "/work/import"})
    response = await project_create_client.post(
        "/v1/imports",
        json=_import_payload("project-import-1", project_id=project_id),
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    session = await project_create_client.get(
        f"/v1/sessions/{response.json()['session_id']}", headers=_headers()
    )
    assert session.status_code == 200, session.text
    assert session.json()["workspace"] == "/work/import"
    assert session.json()["project_id"] == project_id

    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.feature_flags import resolve_feature_flags
    from tests.server.integration.test_sessions_attribution import _bind_runner

    source_id = response.json()["session_id"]
    project_create_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory"}
    )
    agent_headers = {
        **_headers(),
        **_bind_runner(db_uri, source_id),
        ORCHESTRATION_SOURCE_HEADER: source_id,
    }
    inherited = await project_create_client.post(
        "/v1/imports",
        json=_import_payload("inherited-import"),
        headers=agent_headers,
    )
    assert inherited.status_code == 201, inherited.text
    imported = SqlAlchemyConversationStore(db_uri).get_conversation(inherited.json()["session_id"])
    assert imported is not None and imported.project_id == project_id
    assert imported.workspace is None


async def test_import_with_unowned_or_unknown_project_is_404(
    project_create_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _seed_claude_import_agent(db_uri)
    bob_project = await _project(project_create_client, {"agent_id": CUSTOM_AGENT_ID}, user=BOB)
    for project_id in ("0" * 32, bob_project):
        response = await project_create_client.post(
            "/v1/imports",
            json=_import_payload("project-import-denied", project_id=project_id),
            headers=_headers(),
        )
        assert response.status_code == 404, response.text
        assert "Project not found" in response.text


PROJECT_REPOSITORY_URL = "https://git.example.com/team/app.git"
OTHER_REPOSITORY_URL = "https://git.example.com/team/other.git"


@pytest.fixture()
def managed_project_app(
    project_create_app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> FastAPI:
    """The project app with two sandbox providers and a recorder for managed launches.

    :param project_create_app: The shared project-create app.
    :param db_uri: Database the managed host store reads.
    :param monkeypatch: Replaces the background launch with a recorder.
    :returns: The same app, now able to provision managed sandboxes.
    """
    project_create_app.state.host_store = HostStore(db_uri)
    project_create_app.state.sandbox_config = parse_sandbox_config(
        {
            "server_url": "https://managed-test.example.com",
            "providers": [{"provider": "modal"}, {"provider": "daytona"}],
        }
    )
    launches: list[dict[str, object]] = []

    async def record_launch(**kwargs: object) -> None:
        launches.append(kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", record_launch)
    project_create_app.state.recorded_launches = launches
    return project_create_app


def _launched(app: FastAPI) -> tuple[list[str], str | None]:
    """The repositories and provider of the single managed launch the app recorded."""
    (launch,) = app.state.recorded_launches
    repos = [
        repo.url if repo.branch is None else f"{repo.url}#{repo.branch}"
        for repo in launch["repos"]
    ]
    return repos, launch["provider"]


async def _await_launch(app: FastAPI) -> None:
    await poll_until_async(lambda: app.state.recorded_launches, timeout_s=5)


MANAGED_PROJECT_CONFIG: dict[str, object] = {
    "agent_id": CUSTOM_AGENT_ID,
    "repository": {"url": PROJECT_REPOSITORY_URL, "branch": "main"},
    "sandbox_provider": "modal",
}


@pytest.mark.parametrize("shape", ["json", "multipart"])
async def test_managed_project_defaults_reach_the_launch(
    managed_project_app: FastAPI,
    project_create_client: httpx.AsyncClient,
    shape: str,
) -> None:
    """A managed create from a sandbox project launches its saved repository and provider."""
    project_id = await _project(project_create_client, MANAGED_PROJECT_CONFIG)
    if shape == "json":
        response = await project_create_client.post(
            "/v1/sessions",
            json={"project_id": project_id, "host_type": "managed"},
            headers=_headers(),
        )
    else:
        response = await project_create_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"project_id": project_id, "host_type": "managed"})},
            files={
                "bundle": (
                    "agent.tar.gz",
                    build_agent_bundle(name="managed-project-upload"),
                    "application/gzip",
                )
            },
            headers=_headers(),
        )
    assert response.status_code == 201, response.text
    await _await_launch(managed_project_app)
    assert _launched(managed_project_app) == ([f"{PROJECT_REPOSITORY_URL}#main"], "modal")


@pytest.mark.parametrize(
    ("extra", "expected_repos", "expected_provider"),
    [
        ({}, [f"{PROJECT_REPOSITORY_URL}#main"], "modal"),
        ({"workspaces": []}, [], "modal"),
        ({"workspace": None}, [], "modal"),
        ({"workspaces": None}, [], "modal"),
        ({"sandbox_provider": None}, [f"{PROJECT_REPOSITORY_URL}#main"], None),
        (
            {"sandbox_provider": "daytona", "workspaces": [OTHER_REPOSITORY_URL]},
            [OTHER_REPOSITORY_URL],
            "daytona",
        ),
    ],
    ids=[
        "omitted",
        "empty-workspaces-list-wins",
        "null-workspace-wins",
        "null-workspaces-wins",
        "null-provider-wins",
        "explicit-provider-and-repos",
    ],
)
async def test_explicit_managed_fields_override_project_defaults(
    managed_project_app: FastAPI,
    project_create_client: httpx.AsyncClient,
    extra: dict[str, object],
    expected_repos: list[str],
    expected_provider: str | None,
) -> None:
    """Only omitted fields take the project's repository and provider."""
    project_id = await _project(project_create_client, MANAGED_PROJECT_CONFIG)
    response = await project_create_client.post(
        "/v1/sessions",
        json={"project_id": project_id, "host_type": "managed", **extra},
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    await _await_launch(managed_project_app)
    assert _launched(managed_project_app) == (expected_repos, expected_provider)


async def test_non_managed_and_placement_creates_take_no_saved_repository(db_uri: str) -> None:
    """Connected-host, sibling and non-managed creates never inherit the saved repository."""
    project_store = SqlAlchemyProjectStore(db_uri)
    project = project_store.create(
        "687b7cb7ac30abf4debfaa578d052ec6",
        "placement-matrix",
        ALICE,
        {**MANAGED_PROJECT_CONFIG, "workspace": "/work/project"},
    )

    host = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(
            project_id=project.id, host_id="host_abc", workspace="/work/other"
        ),
        user_id=ALICE,
        project_store=project_store,
    )
    assert host.body.workspaces is None
    assert host.body.workspace == "/work/other"

    sibling = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(
            project_id=project.id,
            agent_id=CUSTOM_AGENT_ID,
            host_type="managed",
            sibling_source_id="conv_source",
        ),
        user_id=ALICE,
        project_store=project_store,
    )
    assert sibling.body.workspaces is None
    assert sibling.body.sandbox_provider is None

    external = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(project_id=project.id),
        user_id=ALICE,
        project_store=project_store,
    )
    assert external.body.workspaces is None
    assert external.body.workspace == "/work/project"


async def test_unconfigured_saved_provider_creates_on_the_default_provider(
    managed_project_app: FastAPI,
    project_create_client: httpx.AsyncClient,
) -> None:
    """A JSON managed create whose saved provider was removed still launches, on the default."""
    project_id = await _project(
        project_create_client,
        {"agent_id": CUSTOM_AGENT_ID, "sandbox_provider": "withdrawn"},
    )
    response = await project_create_client.post(
        "/v1/sessions",
        json={"project_id": project_id, "host_type": "managed"},
        headers=_headers(),
    )
    assert response.status_code == 201, response.text
    await _await_launch(managed_project_app)
    assert _launched(managed_project_app) == ([], None)


@pytest.mark.parametrize("launchable", [("modal",), ()], ids=["offered", "withdrawn"])
async def test_saved_provider_is_inherited_only_while_the_server_offers_it(
    db_uri: str, launchable: tuple[str, ...]
) -> None:
    """A saved provider that is no longer configured is not inherited into the create."""
    project_store = SqlAlchemyProjectStore(db_uri)
    project = project_store.create(
        "987b7cb7ac30abf4debfaa578d052ec6",
        f"provider-{len(launchable)}",
        ALICE,
        {**MANAGED_PROJECT_CONFIG, "repository": None},
    )
    resolved = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(project_id=project.id, host_type="managed"),
        user_id=ALICE,
        project_store=project_store,
        launchable_sandbox_providers=launchable,
    )
    assert resolved.body.sandbox_provider == ("modal" if launchable else None)


async def test_managed_child_inherits_its_parent_instead_of_project_defaults(db_uri: str) -> None:
    """A child of a managed session keeps its parent's placement, not the project's."""
    project_store = SqlAlchemyProjectStore(db_uri)
    project = project_store.create(
        "887b7cb7ac30abf4debfaa578d052ec6",
        "child-inherits",
        ALICE,
        MANAGED_PROJECT_CONFIG,
    )
    child = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(
            project_id=project.id,
            agent_id=CUSTOM_AGENT_ID,
            host_type="managed",
            parent_session_id="conv_parent",
        ),
        user_id=ALICE,
        project_store=project_store,
    )
    assert child.body.sandbox_provider is None
    assert child.body.workspaces is None


async def test_legacy_string_repository_is_ignored_without_failing_the_create(db_uri: str) -> None:
    """A repository saved as a bare string or with extra keys is ignored, not an error."""
    project_store = SqlAlchemyProjectStore(db_uri)
    for index, repository in enumerate(
        [PROJECT_REPOSITORY_URL, {"url": PROJECT_REPOSITORY_URL, "extra": 1}]
    ):
        project = project_store.create(
            f"787b7cb7ac30abf4debfaa578d05{index}ec6",
            f"legacy-repository-{index}",
            ALICE,
            {"agent_id": CUSTOM_AGENT_ID, "repository": repository, "sandbox_provider": "modal"},
        )
        resolved = await resolve_project_session_create(
            body=ProjectSessionCreateRequest(project_id=project.id, host_type="managed"),
            user_id=ALICE,
            project_store=project_store,
            launchable_sandbox_providers=("modal",),
        )
        assert resolved.body.workspaces is None
        assert resolved.body.sandbox_provider == "modal"
