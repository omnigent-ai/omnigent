"""The Lead's home_space_set tool: who may link a Space to the Home tab, and which Space."""

from pathlib import Path
from typing import Any

import pytest

from omnigent.factory import tools as factory_tools
from omnigent.factory.project_settings import factory_settings
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    _agent_in,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import _share
from tests.server.test_factory_lead_reviewer_set import _team
from tests.server.test_factory_tools import _as, _call, _rpc, _session_of
from tests.server.test_project_access_provider import BOB

pytestmark = pytest.mark.asyncio

NO_SPACE = "0" * 32


def _state(store: LocalSpaceStore, space_id: str) -> ImmutableDocumentStore:
    return ImmutableDocumentStore(store.space_files(space_id), "code/state", limits=StoreLimits())


def _space(
    store: LocalSpaceStore,
    name: str = "overview",
    *,
    owner: str = ALICE,
    published: bool = True,
    template: bool = False,
) -> str:
    space = store.create(owner, name)
    state = _state(store, space.id)
    if template:
        state.create("settings", "current", {"mode": "template"}, "settings", owner)
    if published:
        state.create("publication", "current", {"revision_id": "r1"}, "publish", owner)
    return space.id


async def _lead_with_spaces(
    make_client: Any, db_uri: str, tmp_path: Path, *, spaces_on: bool = True
) -> tuple[Any, str, dict[str, str], LocalSpaceStore]:
    client, project, _, lead = await _team(make_client, db_uri)
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    state = client._transport.app.state
    state.space_store = store
    state.spaces_available = lambda: spaces_on
    return client, project, lead, store


def _linked(client: Any, project: str) -> object:
    stored = client._transport.app.state.factory.project(project)
    return factory_settings(stored.config).get("home_space_id")


async def test_the_lead_links_the_owners_published_space_and_the_call_is_audited(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(factory_tools, "add_audit_attrs", lambda **attrs: audited.append(attrs))
    first = _space(store)
    failed, result = await _call(client, lead, "home_space_set", space_id=first)
    assert not failed, result
    assert result == {
        "object": "project.home_space",
        "home_space_id": first,
        "previous_home_space_id": None,
    }
    assert _linked(client, project) == first
    assert audited == [
        {
            "factory_tool": "home_space_set",
            "source_session_id": lead[ORCHESTRATION_SOURCE_HEADER],
            "space_id": first,
            "previous_space_id": "",
        }
    ]
    # A linked Space may be replaced by another of the owner's; the old id is reported.
    second = _space(store, "rebuilt overview")
    audited.clear()
    failed, result = await _call(client, lead, "home_space_set", space_id=second)
    assert not failed, result
    assert result["previous_home_space_id"] == first and _linked(client, project) == second
    assert audited[0]["previous_space_id"] == first and audited[0]["space_id"] == second


async def test_the_tool_cannot_unlink(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    failed, _ = await _call(client, lead, "home_space_set", space_id=space)
    assert not failed
    for value in (None, "", "Not A Space!"):
        failed, _ = await _call(client, lead, "home_space_set", parse_json=False, space_id=value)
        assert failed, value
    assert _linked(client, project) == space


async def test_only_the_leads_own_session_may_call(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    # Another role's session in the project.
    other = _agent_in(db_uri, project)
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


async def test_the_person_the_session_acts_for_must_be_the_owner(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    _share(db_uri, project, LEVEL_READ)
    _as(db_uri, lead, BOB)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed, message
    assert _linked(client, project) is None


async def test_a_project_others_can_edit_is_refused(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    _share(db_uri, project, LEVEL_EDIT)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "others can edit" in message, message
    assert _linked(client, project) is None


async def test_a_failed_grant_check_refuses(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    factory = client._transport.app.state.factory

    def broken(_project: object) -> bool:
        raise RuntimeError("grants unavailable")

    monkeypatch.setattr(factory, "project_has_other_editors", broken)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "couldn't be checked" in message, message
    assert _linked(client, project) is None


async def test_spaces_off_or_the_beta_gate_closed_refuses(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, project, lead, store = await _lead_with_spaces(
        client_for, db_uri, tmp_path, spaces_on=False
    )
    space = _space(store)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "Spaces aren't available" in message, message
    client._transport.app.state.spaces_available = lambda: True
    monkeypatch.setattr(client._transport.app.state.factory, "beta_ready", lambda: False)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "Spaces aren't available" in message, message
    assert _linked(client, project) is None


@pytest.mark.parametrize("kind", ["missing", "not owned", "template", "unpublished"])
async def test_the_space_must_be_the_owners_published_non_template(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    kind: str,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = {
        "missing": NO_SPACE,
        "not owned": _space(store, owner=BOB),
        "template": _space(store, template=True),
        "unpublished": _space(store, published=False),
    }[kind]
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "published Space of the owner's" in message, message
    assert _linked(client, project) is None


async def test_the_tool_is_listed_for_the_lead(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, _, lead, _ = await _lead_with_spaces(client_for, db_uri, tmp_path)
    listed = await _rpc(client, lead, "tools/list")
    tool = next(t for t in listed.json()["result"]["tools"] if t["name"] == "home_space_set")
    assert tool["inputSchema"]["required"] == ["space_id"]


async def test_an_owner_whose_account_is_gone_is_refused(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)

    class Gone:
        def account_registrations(self, _ids: Any) -> dict[str, str]:
            return {}

        def outlived_accounts(self, ids: Any) -> set[str]:
            return set(ids)

        def deleted_accounts(self, _ids: Any) -> set[str]:
            return set()

    monkeypatch.setattr(client._transport.app.state, "permission_store", Gone())
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "account is gone" in message, message
    assert _linked(client, project) is None
