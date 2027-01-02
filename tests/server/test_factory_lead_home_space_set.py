"""Guard the Lead's Home linking permissions and keep unrelated Spaces private."""

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from omnigent import debug_logging as dl
from omnigent.db.db_models import SqlUser
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.planes.home_spaces import HOME_SPACE_BUILD_PATH
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.space_tools import execute_space_tool
from omnigent.server.auth import LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner
from omnigent.server.schemas import SessionEventInput
from omnigent.spaces.access import account_space_registration
from omnigent.spaces.documents import ImmutableDocumentStore
from omnigent.spaces.service import MAX_SESSION_SPACES, SHELF_ROOT
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.space_store import NotFound
from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore
from tests._helpers.home_space import files_by_content, share_project
from tests._helpers.space_seed import published_space
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    _agent_in,
    _message,
    client_for,  # noqa: F401
)
from tests.server.test_factory_lead_reviewer_set import _team as _reviewer_team
from tests.server.test_factory_tools import _session_of

pytestmark = pytest.mark.asyncio


async def _with_turn(db_uri: str, session: dict[str, str]) -> dict[str, str]:
    """*session*'s headers plus the proof of a running turn the owner opened."""
    from tests.server.test_factory_turn_actor import _deliver_runner_events

    session_id, _ = _session_of(session)
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(lambda request: httpx.Response(202, json={"queued": True})),
    ) as runner:
        opening_id = await _forward_event_to_runner(
            session_id,
            conversation,
            SessionEventInput(**_message("Open the turn")),
            store,
            runner,
            created_by=ALICE,
            user_authored=True,
            factory=None,
        )
    turn_id = f"resp_{uuid.uuid4().hex}"
    await _deliver_runner_events(
        store,
        session_id,
        [
            {
                "type": "response.in_progress",
                "response": {"id": turn_id, "model": "test"},
                "persisted_item_id": opening_id,
            }
        ],
    )
    return {**session, "X-Omnigent-Turn-Id": turn_id, "X-Omnigent-Turn-Item-Id": opening_id}


async def _call(
    client: Any,
    session: dict[str, str],
    tool: str,
    /,
    *,
    parse_json: bool = True,
    **arguments: Any,
) -> tuple[bool, Any]:
    """Call *tool* from *session*, with its turn proof headers when it has them."""
    session_id, token = _session_of(session)
    proof = {k: v for k, v in session.items() if k.startswith("X-Omnigent-Turn-")}
    response = await client.post(
        "/v1/factory/mcp",
        headers={
            **HEADERS,
            "X-Forwarded-Email": session.get("X-Forwarded-Email", ALICE),
            "X-Omnigent-Session-Id": session_id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
            **proof,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    text = result["content"][0]["text"]
    if result.get("isError"):
        return True, text
    return False, json.loads(text) if parse_json else text


def _space(store: LocalSpaceStore, name: str = "overview") -> str:
    return published_space(store, name, owner=ALICE)


async def _lead_with_spaces(
    make_client: Any, db_uri: str, tmp_path: Path, *, spaces_on: bool = True
) -> tuple[Any, str, dict[str, str], LocalSpaceStore]:
    """A team on a server built with a Spaces store; the Spaces flag decides availability."""
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    client, project, _, lead = await _reviewer_team(
        lambda _: make_client("factory,spaces" if spaces_on else "factory", space_store=store),
        db_uri,
    )
    return client, project, lead, store


@contextmanager
def _emitted_audit_rows() -> Iterator[list[dl.DebugLogRow]]:
    """The audit rows the server emits, as the debug-log sink receives them."""
    rows: list[dl.DebugLogRow] = []

    def send(batch: list[dl.DebugLogRow]) -> None:
        rows.extend(batch)

    previous = dl._active_sink
    dl.attach_debug_log_sink([], source="server", level=logging.INFO, send=send)
    sink = dl._active_sink
    assert sink is not None
    try:
        yield rows
    finally:
        sink.flush()
        dl.audit_event_logger().removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        sink.close()
        dl._active_sink = previous


def _tool_audit(rows: list[dl.DebugLogRow]) -> list[dict[str, str]]:
    return [
        dict(row["attributes"])
        for row in rows
        if row["attributes"].get("factory_tool") == "home_space_set"
    ]


def _linked(client: Any, project: str) -> object:
    stored = client._transport.app.state.factory.project(project)
    return factory_settings(stored.config).get("home_space_id")


async def test_project_roles_build_and_maintain_home_with_editor_and_manager_shares(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, _ = await _lead_with_spaces(client_for, db_uri, tmp_path)
    lead = await _with_turn(db_uri, lead)
    for user, level in (
        ("editor@example.test", LEVEL_EDIT),
        ("manager@example.test", LEVEL_MANAGE),
    ):
        SqlAlchemyPermissionStore(db_uri).ensure_user(user)
        share_project(db_uri, project, user, level)
    factory = client._transport.app.state.factory
    assert factory.project_has_other_editors(factory.project(project))
    role = next(
        item
        for item in factory.identities.list_identities(project, limit=10).items
        if not item.is_lead
    )
    other = _agent_in(db_uri, project)
    other_id, _ = _session_of(other)
    factory.conversation_store.set_labels(other_id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
    assert factory.identities.set_active_session(project, role.id, other_id)

    async def space_tool(session: dict[str, str], tool: str, **arguments: Any) -> Any:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client._transport.app),
            base_url="http://test",
            headers=session,
        ) as agent:
            result = json.loads(
                await execute_space_tool(
                    tool,
                    json.dumps(arguments),
                    server_client=agent,
                    conversation_id=_session_of(session)[0],
                )
            )
        assert "error" not in result, result
        return result

    space = await space_tool(lead, "sys_space_create", name="Project Home")
    assert space["shown_in_session"] == _session_of(lead)[0]
    described = await space_tool(lead, "sys_space_describe", space_id=space["id"])
    assert described["space"]["id"] == space["id"]
    assert described["published_revision"] is None
    response = await client.get(f"/v1/spaces/{space['id']}/describe", headers=other)
    assert response.status_code == 403, response.text
    # Before linking, the exception covers only the Lead's build and first publication.
    for session in (lead, other):
        for suffix in ("", "/content"):
            response = await client.get(f"/v1/spaces/{space['id']}{suffix}", headers=session)
            assert response.status_code == 403, response.text
    response = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        headers=other,
        json={"html": "<main>Another role</main>", "sdk_version": 1},
    )
    assert response.status_code == 403, response.text
    response = await client.post("/v1/spaces", headers=other, json={"name": "Another build"})
    assert response.status_code == 403, response.text
    response = await client.post(
        "/v1/spaces", headers=lead, json={"name": "Template", "as_template": True}
    )
    assert response.status_code == 403, response.text
    capability_refusal = (
        "A Home space that project roles build or maintain in a shared project can't read "
        "sessions or tickets; the project owner can add those capabilities by editing it directly"
    )
    unchanged = files_by_content(tmp_path / "spaces")
    for capability in ("sessions.read", "tickets.read"):
        response = await client.post(
            f"/v1/spaces/{space['id']}/revisions",
            headers=lead,
            json={
                "html": "<main>Project Home</main>",
                "sdk_version": 1,
                "capabilities": [capability],
            },
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
        assert response.json()["error"]["message"] == capability_refusal
        assert files_by_content(tmp_path / "spaces") == unchanged
    described = await space_tool(lead, "sys_space_describe", space_id=space["id"])
    assert described["published_revision"] is None
    revision = await space_tool(
        lead,
        "sys_space_revision_create",
        space_id=space["id"],
        html="<main>Project Home</main>",
        sdk_version=1,
        capabilities=["data.read", "data.write"],
        collections={"cards": {"type": "object"}},
        guide="# Project Home",
    )
    draft = await space_tool(
        lead,
        "sys_space_revision_get",
        space_id=space["id"],
        revision_id=revision["id"],
    )
    assert draft["revision_id"] == revision["id"]
    assert draft["html"] == "<main>Project Home</main>"
    response = await client.get(
        f"/v1/spaces/{space['id']}/revisions/{revision['id']}", headers=other
    )
    assert response.status_code == 403, response.text
    publication = await space_tool(
        lead,
        "sys_space_publish",
        space_id=space["id"],
        revision_id=revision["id"],
        if_version=None,
    )
    assert publication["published_revision"] == revision["id"]
    response = await client.post(
        f"/v1/spaces/{space['id']}/publish",
        headers=lead,
        json={"revision_id": revision["id"], "if_version": publication["version"]},
    )
    assert response.status_code == 403, response.text
    failed, linked = await _call(client, lead, "home_space_set", space_id=space["id"])
    assert not failed, linked
    assert _linked(client, project) == space["id"]
    routed = await client.get(
        f"/v1/spaces/{space['id']}/session",
        params={"project_id": project},
        headers=HEADERS,
    )
    assert routed.status_code == 200, routed.text
    assert routed.json()["home_session_id"] == _session_of(lead)[0]

    owner_revision = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        headers=HEADERS,
        json={
            "base_revision_id": revision["id"],
            "capabilities": ["data.read", "data.write", "sessions.read", "tickets.read"],
        },
    )
    assert owner_revision.status_code == 201, owner_revision.text
    unchanged = files_by_content(tmp_path / "spaces")
    for suffix, body in (
        ("revisions", {"base_revision_id": owner_revision.json()["id"]}),
        (
            "publish",
            {"revision_id": owner_revision.json()["id"], "if_version": publication["version"]},
        ),
    ):
        response = await client.post(
            f"/v1/spaces/{space['id']}/{suffix}", headers=other, json=body
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
        assert response.json()["error"]["message"] == capability_refusal
        assert files_by_content(tmp_path / "spaces") == unchanged
    content = await client.get(f"/v1/spaces/{space['id']}/content", headers=HEADERS)
    assert content.status_code == 200, content.text
    assert content.json()["html"] == "<main>Project Home</main>"
    changed = await space_tool(
        other,
        "sys_space_revision_create",
        space_id=space["id"],
        base_revision_id=revision["id"],
        html="<main>Maintained Project Home</main>",
    )
    publication = await space_tool(
        other,
        "sys_space_publish",
        space_id=space["id"],
        revision_id=changed["id"],
        if_version=publication["version"],
    )
    assert publication["published_revision"] == changed["id"]
    content = await client.get(f"/v1/spaces/{space['id']}/content", headers=HEADERS)
    assert content.status_code == 200, content.text
    assert content.json()["html"] == "<main>Maintained Project Home</main>"

    private = await client.post("/v1/spaces", headers=HEADERS, json={"name": "Private notes"})
    assert private.status_code == 201, private.text
    private_base = f"/v1/spaces/{private.json()['id']}"
    pinned = await client.put(f"{private_base}/pin", headers=HEADERS, json={"pinned": True})
    assert pinned.status_code == 200, pinned.text
    assert private.json()["id"] in {item["id"] for item in pinned.json()["pinned"]}
    private_revision = await client.post(
        f"{private_base}/revisions",
        headers=HEADERS,
        json={
            "html": "<main>Private notes</main>",
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": {"cards": {"type": "object"}},
            "guide": "# Private notes",
        },
    )
    assert private_revision.status_code == 201, private_revision.text
    private_publication = await client.post(
        f"{private_base}/publish",
        headers=HEADERS,
        json={"revision_id": private_revision.json()["id"], "if_version": None},
    )
    assert private_publication.status_code == 200, private_publication.text
    response = await client.put(
        f"{private_base}/sessions/{_session_of(lead)[0]}",
        headers=HEADERS,
        json={"linked": True},
    )
    assert response.status_code == 200, response.text
    response = await client.put(
        f"/v1/spaces/{space['id']}/sessions/{_session_of(lead)[0]}",
        headers=lead,
        json={"linked": True},
    )
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [space["id"]]
    assert response.json()["next_cursor"] is None
    for index, session in enumerate((lead, other)):
        record = await space_tool(
            session,
            "sys_space_records",
            space_id=space["id"],
            op="create",
            collection="cards",
            value={"title": f"Update {index}"},
        )
        assert record["value"]["title"] == f"Update {index}"
        updated = await space_tool(
            session,
            "sys_space_records",
            space_id=space["id"],
            op="replace",
            collection="cards",
            id=record["id"],
            if_version=record["version"],
            value={"title": f"Maintained {index}"},
        )
        assert updated["value"]["title"] == f"Maintained {index}"
        for suffix in ("", "/content"):
            response = await client.get(f"/v1/spaces/{space['id']}{suffix}", headers=session)
            assert response.status_code == 200, response.text
        for method, path, body in (
            ("GET", "/v1/spaces", None),
            ("PUT", f"/v1/spaces/{space['id']}/pin", {"pinned": True}),
            ("PUT", f"/v1/spaces/{space['id']}/share-mode", {"mode": "space"}),
            ("POST", f"/v1/spaces/{space['id']}/copy", {"name": "Copy"}),
            ("PATCH", f"/v1/spaces/{space['id']}", {"name": "Renamed"}),
            ("PUT", f"/v1/spaces/{space['id']}/session", {"session_id": _session_of(session)[0]}),
            ("DELETE", f"/v1/spaces/{space['id']}", None),
            ("GET", private_base, None),
            ("GET", f"{private_base}/content", None),
            ("GET", f"{private_base}/describe", None),
            ("GET", f"{private_base}/revisions/{private_revision.json()['id']}", None),
            (
                "POST",
                f"{private_base}/revisions",
                {"html": "<main>Changed</main>", "sdk_version": 1},
            ),
            (
                "POST",
                f"{private_base}/rpc",
                {
                    "protocol": 1,
                    "request_id": "private-records",
                    "revision_id": private_revision.json()["id"],
                    "method": "data.v1.list",
                    "params": {"collection": "cards"},
                },
            ),
            (
                "POST",
                f"{private_base}/rpc",
                {
                    "protocol": 1,
                    "request_id": "private-write",
                    "revision_id": private_revision.json()["id"],
                    "method": "data.v1.create",
                    "params": {
                        "collection": "cards",
                        "value": {"title": "Forbidden"},
                        "operation_id": "private-write",
                    },
                },
            ),
            (
                "POST",
                f"{private_base}/publish",
                {
                    "revision_id": private_revision.json()["id"],
                    "if_version": private_publication.json()["version"],
                },
            ),
            ("DELETE", private_base, None),
        ):
            response = await client.request(method, path, headers=session, json=body)
            assert response.status_code == 403, (method, path, response.text)
        assert (await client.get(private_base, headers=HEADERS)).status_code == 200

    # The server-written build record must not retain access after Home is replaced.
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"home_space_id": private.json()["id"]}
    )
    for session in (lead, other):
        response = await client.get(f"/v1/spaces/{space['id']}/content", headers=session)
        assert response.status_code == 403, response.text
        response = await client.post(
            f"/v1/spaces/{space['id']}/publish",
            headers=session,
            json={"revision_id": revision["id"], "if_version": publication["version"]},
        )
        assert response.status_code == 403, response.text
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"home_space_id": space["id"]}
    )

    base = f"/v1/spaces/{space['id']}"
    for user in ("outsider@example.test", "editor@example.test", "manager@example.test"):
        SqlAlchemyPermissionStore(db_uri).ensure_user(user)
        # Project sharing grants no access to the owner's Spaces or role credentials.
        response = await client.get(base, headers={"X-Forwarded-Email": user})
        assert response.status_code == 404, response.text
        response = await client.post(
            f"{base}/publish",
            headers={**lead, "X-Forwarded-Email": user},
            json={"revision_id": revision["id"], "if_version": publication["version"]},
        )
        assert response.status_code == 403, response.text
        response = await client.post(
            "/v1/factory/mcp",
            headers={
                **lead,
                "X-Forwarded-Email": user,
                "X-Omnigent-Session-Id": _session_of(lead)[0],
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "home_space_set", "arguments": {"space_id": space["id"]}},
            },
        )
        assert response.status_code in (403, 404) or (
            response.status_code == 200 and response.json()["result"].get("isError")
        ), response.text
    assert _linked(client, project) == space["id"]


@pytest.mark.parametrize("level", [LEVEL_EDIT, LEVEL_MANAGE])
@pytest.mark.parametrize(
    "choice",
    ["private", "private-unlinked", "current", "candidate", "other-project", "other-session"],
)
async def test_shared_home_link_accepts_only_current_home_or_the_leads_candidate(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    level: int,
    choice: str,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    lead = await _with_turn(db_uri, lead)
    current = None if choice == "private-unlinked" else _space(store, "Current Home")
    if current is not None:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=ALICE, changes={"home_space_id": current}
        )
    share_project(db_uri, project, "teammate@example.test", level)
    target = current if choice == "current" else _space(store, "Another published Space")
    if choice in ("candidate", "other-project", "other-session"):
        provenance = {"project_id": project, "source_session_id": _session_of(lead)[0]}
        if choice == "other-project":
            provenance["project_id"] = uuid.uuid4().hex
        elif choice == "other-session":
            provenance["source_session_id"] = uuid.uuid4().hex
        files = store.space_files(target)
        files.mkdirs("factory")
        files.create_json(HOME_SPACE_BUILD_PATH, provenance)
    failed, result = await _call(client, lead, "home_space_set", space_id=target)
    if choice in ("current", "candidate"):
        assert not failed, result
        assert result["previous_home_space_id"] == current
        assert _linked(client, project) == target
    else:
        assert failed, result
        assert result == "The Home space of a project others can edit is the owner's to choose"
        assert _linked(client, project) == current


async def test_home_session_unlink_hides_other_spaces_and_their_cursor(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    home = _space(store, "Current Home")
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"home_space_id": home}
    )
    share_project(db_uri, project, "editor@example.test", LEVEL_EDIT)
    session_id, _ = _session_of(lead)
    # A persisted shelf can outlive the page limit; unlinking must keep it private.
    private = [
        store.create(ALICE, f"Private {index}").id for index in range(MAX_SESSION_SPACES + 1)
    ]
    shelf = ImmutableDocumentStore(store.user_files(ALICE), SHELF_ROOT)
    shelf.create(
        "sessions",
        hashlib.sha256(session_id.encode()).hexdigest()[:32],
        {"session_id": session_id, "spaces": [home, *private], "hidden": []},
        "seed-session-spaces",
        ALICE,
    )
    visible_to_owner = await client.get(f"/v1/spaces/sessions/{session_id}", headers=HEADERS)
    assert visible_to_owner.status_code == 200, visible_to_owner.text
    assert visible_to_owner.json()["next_cursor"] is not None
    response = await client.put(
        f"/v1/spaces/{home}/sessions/{session_id}", headers=lead, json={"linked": False}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"session_id": session_id, "items": [], "next_cursor": None}
    visible_to_owner = await client.get(f"/v1/spaces/sessions/{session_id}", headers=HEADERS)
    assert visible_to_owner.status_code == 200, visible_to_owner.text
    assert visible_to_owner.json()["next_cursor"] is not None
    assert home not in {item["id"] for item in visible_to_owner.json()["items"]}


async def test_a_failed_home_provenance_write_discards_the_candidate(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, project, lead, _ = await _lead_with_spaces(client_for, db_uri, tmp_path)
    share_project(db_uri, project, "editor@example.test", LEVEL_EDIT)
    original_create = LocalSpaceFiles.create_json
    written = []

    def fail_after_marker_write(files: LocalSpaceFiles, path: str, value: dict) -> None:
        original_create(files, path, value)
        if path == HOME_SPACE_BUILD_PATH:
            written.append(value)
            raise NotFound("Injected Home provenance write failure")

    monkeypatch.setattr(LocalSpaceFiles, "create_json", fail_after_marker_write)
    response = await client.post("/v1/spaces", headers=lead, json={"name": "Project Home"})
    assert response.status_code == 404, response.text
    assert response.json()["error"]["message"] == "Injected Home provenance write failure"
    assert written == [{"project_id": project, "source_session_id": _session_of(lead)[0]}]
    owned = await client.get("/v1/spaces", headers=HEADERS)
    assert owned.status_code == 200, owned.text
    assert owned.json()["items"] == []
    assert _linked(client, project) is None


@pytest.mark.parametrize(
    "path, grant_limit, expected_status",
    [
        ("source", 1000, 200),
        ("source", 100, 403),
        ("home-delivery", 1000, 200),
        ("home-delivery", 100, 403),
        ("home-non-router-delivery", 1000, 403),
        ("home-non-router-delivery", 100, 403),
        ("ordinary-delivery", 1000, 200),
        ("ordinary-delivery-factory-off", 1000, 200),
    ],
)
async def test_home_source_privacy_scan_is_bounded_and_not_repeated(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    grant_limit: int,
    expected_status: int,
    path: str,
) -> None:
    from omnigent.server import spaces as space_routes
    from omnigent.server.auth import LEVEL_READ

    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    home = _space(store) if path == "source" else store.create(ALICE, "Home").id
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"home_space_id": home}
    )
    source, _ = _session_of(lead)
    ordinary_delivery = path.startswith("ordinary-delivery")
    target = store.create(ALICE, "Ordinary Space").id if ordinary_delivery else home
    base = f"/v1/spaces/{target}"
    action_body = {"action": "run", "params": {}, "operation_id": "bounded-delivery"}
    action_id = None
    if path != "source":
        if ordinary_delivery or path == "home-non-router-delivery":
            source, _ = _session_of(_agent_in(db_uri, project))
        revision = await client.post(
            f"{base}/revisions",
            headers=HEADERS,
            json={
                "html": "<main>Actions</main>",
                "sdk_version": 1,
                "actions": [
                    {"name": "run", "description": "Run work", "params": {"type": "object"}}
                ],
            },
        )
        assert revision.status_code == 201, revision.text
        publication = await client.post(
            f"{base}/publish",
            headers=HEADERS,
            json={"revision_id": revision.json()["id"], "if_version": None},
        )
        assert publication.status_code == 200, publication.text
        registered = await client.put(
            f"{base}/session", headers=HEADERS, json={"session_id": source}
        )
        assert registered.status_code == 200, registered.text
        action = await client.post(f"{base}/actions", headers=HEADERS, json=action_body)
        assert action.status_code == 201, action.text
        action_id = action.json()["id"]
    share_project(db_uri, project, "editor@example.test", LEVEL_EDIT)
    permissions = SqlAlchemyPermissionStore(db_uri)
    # More than two ordinary 100-grant pages, including the source owner's grant.
    for index in range(201):
        reader = f"reader{index:03d}@example.test"
        permissions.ensure_user(reader)
        permissions.grant(reader, source, LEVEL_READ)
    monkeypatch.setattr(space_routes, "HOME_SESSION_GRANT_LIMIT", grant_limit)
    if path == "ordinary-delivery-factory-off":
        monkeypatch.setattr(
            client._transport.app.state,
            "feature_flags",
            resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"}),
        )
    grant_bounds: list[tuple[int, int]] = []

    def record_grant_bound(
        _connection: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any
    ) -> None:
        if "FROM session_permissions" in sql and "ORDER BY session_permissions.user_id" in sql:
            grant_bounds.append((parameters[-2], parameters[-1]))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record_grant_bound)
    try:
        with recorded_statements(db_uri) as statements:
            if path == "source":
                response = await client.get(base, headers=lead)
            else:
                response = await client.post(
                    f"{base}/actions/{action_id}/delivery",
                    headers=HEADERS,
                    json={"session_id": source},
                )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_grant_bound)
    status = expected_status
    if ordinary_delivery:
        status = 200
    elif path == "home-non-router-delivery":
        status = 403
    assert response.status_code == status, response.text
    grant_pages = [
        sql
        for sql in statements
        if "FROM session_permissions" in sql and "ORDER BY session_permissions.user_id" in sql
    ]
    assert len(grant_pages) == (0 if ordinary_delivery else 1), statements
    assert all("LIMIT" in sql for sql in grant_pages)
    assert grant_bounds == ([] if ordinary_delivery else [(grant_limit + 1, 0)])
    if path == "source":
        for table, expected in (
            ("projects", 1 if expected_status == 200 else 0),
            ("project_identities", 2 if expected_status == 200 else 0),
        ):
            reads = [sql for sql in statements if re.search(rf"\bFROM\s+{table}\b", sql)]
            assert len(reads) == expected, (table, reads)
    else:
        # Includes account/auth, Home discovery and the existing action-progress reads.
        reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        assert len(reads) <= 40, statements
        # Per-connection PRAGMAs vary with pooling; count the statements that do work.
        assert (
            len([sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]) <= 40
        )
        # The target is loaded once; a non-router Home target also resolves the actual router.
        conversation_reads = [
            sql
            for sql in reads
            if re.search(
                r"\bFROM conversations\s+WHERE conversations\.workspace_id = \S+"
                r" AND conversations\.id = \S+",
                sql,
            )
        ]
        assert len(conversation_reads) == (2 if path == "home-non-router-delivery" else 1), (
            statements
        )
        project_reads = [sql for sql in reads if re.search(r"\bFROM projects\b", sql)]
        assert len(project_reads) == (0 if path.endswith("factory-off") else 1), statements
        if ordinary_delivery:
            for table, expected in (
                ("project_shares", 0),
                ("project_identities", 0),
            ):
                table_reads = [sql for sql in reads if re.search(rf"\bFROM\s+{table}\b", sql)]
                assert len(table_reads) == expected, (table, table_reads)
        replay = await client.post(f"{base}/actions", headers=HEADERS, json=action_body)
        assert replay.status_code == 201, replay.text
        assert replay.json()["delivered"] is (status == 200)
    assert not [sql for sql in statements if is_write_statement(sql)]


@pytest.mark.parametrize(
    "restriction",
    ["ordinary", "stale", "capped", "direct-editor", "side-chat", "parent", "lapsed"],
)
async def test_shared_project_home_keeps_session_restrictions(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    restriction: str,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    share_project(db_uri, project, "editor@example.test", LEVEL_EDIT)
    factory = client._transport.app.state.factory
    source, _ = _session_of(lead)
    if restriction == "ordinary":
        factory.conversation_store.delete_label(source, PROJECT_IDENTITY_LABEL_KEY)
    elif restriction == "stale":
        assert factory.identities.set_active_session(project, LEAD_IDENTITY_UUID, None)
    elif restriction == "capped":
        from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

        factory.conversation_store.set_labels(source, {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    elif restriction == "direct-editor":
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.ensure_user("editor@example.test")
        permissions.grant("editor@example.test", source, LEVEL_EDIT)
    elif restriction == "side-chat":
        factory.conversation_store.set_labels(
            source, {SIDE_CHAT_SOURCE_LABEL_KEY: uuid.uuid4().hex}
        )
    elif restriction == "parent":
        lead = _agent_in(db_uri, project, parent_session_id=source)
        child, _ = _session_of(lead)
        factory.conversation_store.set_labels(
            child, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
        )
        assert factory.identities.set_active_session(project, LEAD_IDENTITY_UUID, child)
    else:
        factory.conversation_store.set_labels(
            source, {PROJECT_IDENTITY_PENDING_LABEL_KEY: "abandoned"}
        )
    home = _space(store)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"home_space_id": home}
    )
    with recorded_statements(db_uri) as statements:
        response = await client.get(f"/v1/spaces/{home}", headers=lead)
    assert response.status_code == 403, response.text
    assert not [sql for sql in statements if is_write_statement(sql)]


async def test_the_lead_links_and_replaces_the_owners_published_space_and_the_call_is_audited(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    lead = await _with_turn(db_uri, lead)
    # A registered owner: the Spaces are seeded under that registration, so forwarding none
    # would make them someone else's.
    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(
            sa.update(SqlUser).where(SqlUser.id == ALICE).values(created_at=1_700_000_000)
        )
    registration = account_space_registration(SqlAlchemyPermissionStore(db_uri), ALICE)
    assert registration is not None
    first = published_space(store, owner=ALICE, registration=registration)
    second = published_space(store, "rebuilt overview", owner=ALICE, registration=registration)
    with _emitted_audit_rows() as rows:
        with recorded_statements(db_uri) as statements:
            failed, result = await _call(client, lead, "home_space_set", space_id=first)
        assert not failed, result

        # The gateway's read of the calling session is the only one authorizing the Lead
        # needs: its conversation, metadata and label reads are each counted once, and the
        # project is read by the gateway gate, the call's caller and the locked write.
        def reads(pattern: str) -> int:
            return sum(1 for sql in statements if re.search(pattern, sql))

        # Any placeholder style: SQLite's "?", PostgreSQL's "%(name)s", MySQL's "%s".
        row = (
            r"FROM conversations\s+WHERE conversations\.workspace_id = \S+"
            r" AND conversations\.id = \S+"
        )
        assert reads(row) == 4, statements
        assert reads(r"FROM omnigent_conversation_metadata") == 6
        assert reads(r"FROM conversation_labels") == 6
        # The gateway gate, the caller and the locked write: authorizing reads no more.
        assert reads(r"\bFROM projects\b") == 3
        # One bounded project-share scan gates linking; session grants still enforce privacy.
        assert reads(r"\bFROM project_shares\b") == 1, statements
        assert reads(r"\bFROM session_permissions\b") == 4, statements
        # One read of the owner's account serves registration and validity.
        assert reads(r"users\.created_at.*users\.deleted_at") == 1
        assert result == {
            "object": "project.home_space",
            "home_space_id": first,
            "previous_home_space_id": None,
        }
        assert _linked(client, project) == first
        # A linked Space may be replaced by another of the owner's; the old id is reported.
        failed, result = await _call(client, lead, "home_space_set", space_id=second)
        assert not failed, result
        assert result["previous_home_space_id"] == first and _linked(client, project) == second
        # No argument can unlink it or add to the call: the setting stays.
        for arguments in ({"space_id": None}, {"space_id": second, "unlink": True}):
            failed, _ = await _call(client, lead, "home_space_set", parse_json=False, **arguments)
            assert failed, arguments
        assert _linked(client, project) == second
        # Each gate closes through its own input and reopens: the Spaces flag, then the
        # deployment's beta readiness.
        state = client._transport.app.state
        third = published_space(
            store, "after the gates reopen", owner=ALICE, registration=registration
        )
        spaces_flags, beta_ready = state.feature_flags, state.factory_beta_ready
        for close in (
            lambda: setattr(
                state, "feature_flags", resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
            ),
            lambda: setattr(state, "factory_beta_ready", lambda: False),
        ):
            close()
            failed, message = await _call(
                client, lead, "home_space_set", parse_json=False, space_id=third
            )
            assert failed and "Spaces aren't available" in message, message
            assert _linked(client, project) == second
            state.feature_flags, state.factory_beta_ready = spaces_flags, beta_ready
        failed, result = await _call(client, lead, "home_space_set", space_id=third)
        assert not failed, result
        assert _linked(client, project) == third
        dl.close_debug_log_sink()
    audited = _tool_audit(rows)
    assert len(audited) == 5
    assert {a["project_id"] for a in audited} == {project}
    # Calls refused before dispatch for invalid arguments aren't tagged; only successful
    # links carry Space-change details.
    audited = [a for a in audited if "space_id" in a]
    assert [(a["space_id"], a["previous_space_id"]) for a in audited] == [
        (first, ""),
        (second, first),
        (third, second),
    ]
    assert [
        (
            a["space_caller"],
            a["space_link_target"],
            a["space_link_action"],
            a["space_link_changed"],
        )
        for a in audited
    ] == [
        ("agent", "factory_project", "link", "true"),
        ("agent", "factory_project", "replace", "true"),
        ("agent", "factory_project", "replace", "true"),
    ]
    assert {a["source_session_id"] for a in audited} == {lead[ORCHESTRATION_SOURCE_HEADER]}


async def test_only_the_leads_own_session_may_call(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    lead = await _with_turn(db_uri, lead)
    space = _space(store)
    # Another role's session in the project.
    other = await _with_turn(db_uri, _agent_in(db_uri, project))
    failed, message = await _call(
        client, other, "home_space_set", parse_json=False, space_id=space
    )
    assert failed and "Only the project's Lead" in message, message
    # A side chat of the Lead is not the Lead's own session.
    source, _ = _session_of(lead)
    factory = client._transport.app.state.factory
    factory.conversation_store.set_labels(source, {SIDE_CHAT_SOURCE_LABEL_KEY: "1"})
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed, message
    assert _linked(client, project) is None
    # A Lead session the Lead identity has moved on from is stale. A new session replaces it
    # (the side chat label is cleared so only the replacement is in question).
    factory.conversation_store.delete_label(source, SIDE_CHAT_SOURCE_LABEL_KEY)
    replacement = await _with_turn(db_uri, _agent_in(db_uri, project))
    new_source, _ = _session_of(replacement)
    factory.conversation_store.set_labels(
        new_source, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    assert factory.identities.set_active_session(project, LEAD_IDENTITY_UUID, new_source)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "Only the project's Lead" in message, message
    assert _linked(client, project) is None
    failed, result = await _call(client, replacement, "home_space_set", space_id=space)
    assert not failed, result
    assert _linked(client, project) == space


async def test_the_lead_may_call_while_another_role_routes_events(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    lead = await _with_turn(db_uri, lead)
    role = next(
        item.id
        for item in client._transport.app.state.factory.identities.list_identities(
            project, limit=10
        ).items
        if item.id != LEAD_IDENTITY_UUID
    )
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={ROUTER_SETTING: role}
    )
    space = _space(store)
    failed, result = await _call(client, lead, "home_space_set", space_id=space)
    assert not failed, result
    assert _linked(client, project) == space


async def test_a_session_with_more_grants_than_the_check_reads_is_refused(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only grants fill the check's page budget without settling it: refused, and the
    read stops at the budget."""
    from fastapi import Request

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory import tools as factory_tools
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    client, project, lead, _store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    session_id, _ = _session_of(lead)
    factory = client._transport.app.state.factory
    source = factory.conversation_store.get_conversation(session_id)
    assert source is not None
    caller = factory_tools.FactoryTools(factory)._caller(source, None)
    request = Request({"type": "http", "app": client._transport.app})
    call = factory_tools._Call(factory, caller, source, request)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for number in range(201):
        reader = f"reader{number:03d}@example.test"
        permissions.ensure_user(reader)
        permissions.grant(reader, session_id, LEVEL_READ)
    monkeypatch.setattr(factory_tools, "_SESSION_GRANT_MAX_PAGES", 2)
    with recorded_statements(db_uri, own_work_only=True) as statements:
        with pytest.raises(OmnigentError, match="owner's alone") as refused:
            factory_tools._require_owner_private_session(call, source, caller.project)
    assert refused.value.code == ErrorCode.FORBIDDEN
    assert _linked(client, project) is None
    assert sum("FROM session_permissions" in sql for sql in statements) == 2, statements


@pytest.mark.parametrize(
    ("level", "refused"),
    [
        (LEVEL_READ, False),
        (LEVEL_COMMENT, True),
        (LEVEL_EDIT, True),
        (LEVEL_MANAGE, True),
    ],
    ids=["read", "comment", "edit", "manage"],
)
async def test_a_commenter_refuses_the_home_link(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    level: int,
    refused: bool,
) -> None:
    """Only session grants that allow agent input block the Home link."""
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    lead = await _with_turn(db_uri, lead)
    session_id, _ = _session_of(lead)
    space = _space(store)
    failed, result = await _call(client, lead, "home_space_set", space_id=space)
    assert not failed, result
    assert _linked(client, project) == space

    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("grantee@example.test")
    permissions.grant("grantee@example.test", session_id, level)
    other_space = _space(store, "other")
    failed, result = await _call(
        client, lead, "home_space_set", parse_json=False, space_id=other_space
    )
    assert failed is refused, result
    if refused:
        assert "owner's alone" in result, result
    assert _linked(client, project) == (space if refused else other_space)
