"""The Lead's board_readers tools: the owner's turn reads and replaces the readers list."""

import uuid
from typing import Any

import pytest

from omnigent.factory.board_readers import board_readers_revision
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_COMMENT, LEVEL_EDIT
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.home_space import one_shot_fault, share_project
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    _agent_in,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import AS_BOB, BOB, _project
from tests.server.test_factory_lead_home_space_set import (
    _call,
    _emitted_audit_rows,
    _with_turn,
)
from tests.server.test_factory_lead_reviewer_set import _team
from tests.server.test_factory_tools import _session_of

pytestmark = pytest.mark.asyncio

GET = "board_readers_get"
SET = "board_readers_set"


def _stored(client: Any, project: str) -> object:
    stored = client._transport.app.state.factory.project(project)
    return factory_settings(stored.config).get("board_readers")


async def _foreign_factory_project(client: Any, db_uri: str) -> str:
    created = await client.post(
        "/v1/projects",
        json={"name": f"Bob's board {uuid.uuid4().hex[:8]}", "config": {"host_type": "managed"}},
        headers=AS_BOB,
    )
    assert created.status_code == 200, created.text
    project_id = str(created.json()["id"])
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=BOB, changes={"enabled": True}
    )
    return project_id


async def test_the_owner_has_the_lead_replace_board_readers_against_its_revision(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client, project, _, lead = await _team(client_for, db_uri)
    lead = await _with_turn(db_uri, lead)
    planning = await _project(client, db_uri)
    support = await _project(client, db_uri)
    plain = await _project(client, db_uri, opted_in=False)
    names = {
        project_id: client._transport.app.state.factory.project(project_id).name
        for project_id in (planning, support)
    }
    with _emitted_audit_rows() as rows:
        failed, read = await _call(client, lead, GET)
        assert not failed, read
        assert read["readers"] == [] and read["max_readers"] == 20
        assert read["revision"] == board_readers_revision([])

        failed, saved = await _call(
            client, lead, SET, readers=[planning, support], base_revision=read["revision"]
        )
        assert not failed, saved
        assert saved["readers"] == [
            {"project_id": reader, "name": names[reader], "factory_project": True}
            for reader in (planning, support)
        ]
        assert saved["added"] == [planning, support] and saved["removed"] == []
        assert saved["revision"] == board_readers_revision([planning, support])
        # Config's Ownership & access reads the owner's settings view, which now lists both.
        settings = await client.get(f"/v1/projects/{project}/factory", headers=HEADERS)
        assert settings.status_code == 200, settings.text
        assert settings.json()["board_readers"] == [planning, support]

        # A write from the earlier read is refused, and nothing changes.
        failed, message = await _call(
            client, lead, SET, parse_json=False, readers=[support], base_revision=read["revision"]
        )
        assert failed and "changed since you read them" in message, message
        assert _stored(client, project) == [planning, support]

        # The Settings route's validation applies; its full grid is in test_project_settings.
        failed, message = await _call(
            client, lead, SET, parse_json=False, readers=[plain], base_revision=saved["revision"]
        )
        assert failed and "isn't a Factory project" in message, message
        assert _stored(client, project) == [planning, support]

        failed, reread = await _call(client, lead, GET)
        assert not failed, reread
        assert reread["readers"] == saved["readers"] and reread["revision"] == saved["revision"]

        # Another person's project the owner can't read is kept by id alone, revealing nothing.
        foreign = await _foreign_factory_project(client, db_uri)
        failed, narrowed = await _call(
            client, lead, SET, readers=[support, foreign], base_revision=reread["revision"]
        )
        assert not failed, narrowed
        assert narrowed["readers"][1] == {
            "project_id": foreign,
            "name": None,
            "factory_project": None,
        }
        assert narrowed["added"] == [foreign] and narrowed["removed"] == [planning]
        # A failed name lookup after the write commits still reports the write and audits it.
        with one_shot_fault(db_uri, "projects", after=r"^\s*UPDATE\s+projects\b") as fault:
            failed, unnamed = await _call(
                client, lead, SET, readers=[planning], base_revision=narrowed["revision"]
            )
        assert not fault["armed"]
        assert not failed, unnamed
        assert unnamed["readers"] == [
            {"project_id": planning, "name": None, "factory_project": None}
        ]
        assert unnamed["removed"] == [support, foreign] and _stored(client, project) == [planning]
        failed, cleared = await _call(
            client, lead, SET, readers=[], base_revision=unnamed["revision"]
        )
        assert not failed, cleared
        assert cleared["removed"] == [planning] and _stored(client, project) == []

    audited = [
        dict(row["attributes"]) for row in rows if row["attributes"].get("factory_tool") == SET
    ]

    source = lead[ORCHESTRATION_SOURCE_HEADER]
    assert [
        (entry["added_reader_project_ids"], entry["removed_reader_project_ids"])
        for entry in audited
    ] == [
        (f"{planning},{support}", ""),
        (foreign, planning),
        (planning, f"{support},{foreign}"),
        ("", planning),
    ]
    assert {entry["factory_tool"] for entry in audited} == {SET}
    assert {entry["source_session_id"] for entry in audited} == {source}
    assert {entry["asker_user_id"] for entry in audited} == {ALICE}
    assert audited[0]["previous_revision"] == read["revision"]
    assert audited[-1]["revision"] == cleared["revision"]


async def test_calls_outside_the_owners_turn_in_the_leads_own_session_are_refused(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client, project, _, lead = await _team(client_for, db_uri)
    reader = await _project(client, db_uri)
    revision = board_readers_revision([])

    async def refused(session: dict[str, str], expected: str) -> None:
        for tool, arguments in (
            (GET, {}),
            (SET, {"readers": [reader], "base_revision": revision}),
        ):
            failed, message = await _call(client, session, tool, parse_json=False, **arguments)
            assert failed and expected in message, (tool, message)
        assert _stored(client, project) is None

    # Without the gateway's proof that the owner opened the turn.
    await refused(lead, "a turn the project's owner opened")
    # Another role's session, even in the owner's turn.
    await refused(await _with_turn(db_uri, _agent_in(db_uri, project)), "Only the project's Lead")
    owned = await _with_turn(db_uri, lead)
    # A side chat of the Lead keeps its persona, not its authority.
    factory = client._transport.app.state.factory
    source, _ = _session_of(owned)
    factory.conversation_store.set_labels(source, {SIDE_CHAT_SOURCE_LABEL_KEY: "1"})
    for tool, arguments in ((GET, {}), (SET, {"readers": [reader], "base_revision": revision})):
        failed, _message = await _call(client, owned, tool, parse_json=False, **arguments)
        assert failed, tool
    assert _stored(client, project) is None
    factory.conversation_store.delete_label(source, SIDE_CHAT_SOURCE_LABEL_KEY)
    # A Lead session someone else can add input to.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("commenter@example.test")
    permissions.grant("commenter@example.test", source, LEVEL_COMMENT)
    await refused(owned, "the owner's alone")
    permissions.revoke("commenter@example.test", source)
    # A project Editor can add input to the Lead's session through the project's shares.
    permissions.ensure_user("editor@example.test")
    share_project(db_uri, project, "editor@example.test", LEVEL_EDIT)
    await refused(owned, "the owner's alone")
    factory.revoke_project(factory.project(project), "editor@example.test", actor=ALICE)
    failed, saved = await _call(client, owned, SET, readers=[reader], base_revision=revision)
    assert not failed, saved
    assert _stored(client, project) == [reader]
