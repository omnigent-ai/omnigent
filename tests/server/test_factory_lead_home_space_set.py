"""The Lead's home_space_set tool: who may link a Space to the Home tab, and which Space."""

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from omnigent import debug_logging as dl
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import Feature
from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    _agent_in,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import _share
from tests.server.test_factory_lead_reviewer_set import _team as _reviewer_team
from tests.server.test_factory_tools import _as, _call, _session_of
from tests.server.test_project_access_provider import BOB

pytestmark = pytest.mark.asyncio


async def _team(make_client: Any, db_uri: str, features: str) -> Any:
    return await _reviewer_team(lambda _: make_client(features), db_uri)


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
    """A team whose server answers the Spaces gate from its real feature flags; the test
    app has no Spaces router, so it only supplies the store."""
    client, project, _, lead = await _team(
        make_client, db_uri, "factory,spaces" if spaces_on else "factory"
    )
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    state = client._transport.app.state
    state.space_store = store
    state.spaces_available = lambda: state.feature_flags.enabled(Feature.SPACES)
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


async def test_the_lead_links_and_replaces_the_owners_published_space_and_the_call_is_audited(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    first = _space(store)
    second = _space(store, "rebuilt overview")
    with _emitted_audit_rows() as rows:
        failed, result = await _call(client, lead, "home_space_set", space_id=first)
        assert not failed, result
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
        dl.close_debug_log_sink()
    audited = _tool_audit(rows)
    assert [(a["space_id"], a["previous_space_id"]) for a in audited] == [
        (first, ""),
        (second, first),
    ]
    assert {a["source_session_id"] for a in audited} == {lead[ORCHESTRATION_SOURCE_HEADER]}


async def test_a_change_the_owner_commits_before_the_write_is_what_gets_replaced(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's own PATCH commits B after the tool read A: the receipt and audit say B."""
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    first, owner_pick, chosen = _space(store, "a"), _space(store, "b"), _space(store, "c")
    failed, _ = await _call(client, lead, "home_space_set", space_id=first)
    assert not failed
    settings = client._transport.app.state.factory.settings
    real_update = settings.update
    done = threading.Event()

    def owner_commits_first(project_id: str, **kwargs: Any) -> Any:
        if not done.is_set():
            done.set()
            SqlAlchemyFactorySettingsStore(db_uri).update(
                project, actor_user_id=ALICE, changes={"home_space_id": owner_pick}
            )
        return real_update(project_id, **kwargs)

    monkeypatch.setattr(settings, "update", owner_commits_first)
    with _emitted_audit_rows() as rows:
        failed, result = await _call(client, lead, "home_space_set", space_id=chosen)
        assert not failed, result
        dl.close_debug_log_sink()
    assert result["previous_home_space_id"] == owner_pick
    assert _linked(client, project) == chosen
    assert [a["previous_space_id"] for a in _tool_audit(rows)][-1] == owner_pick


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


async def test_the_lead_may_call_while_another_role_routes_events(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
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


async def test_a_failed_grant_read_refuses(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sharing provider fails; the project's own eligibility decision stays real."""
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    provider = client._transport.app.state.factory._access_provider

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("grants unavailable")

    monkeypatch.setattr(provider, "grants", unavailable)
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "couldn't be checked" in message, message
    assert _linked(client, project) is None


@pytest.mark.parametrize("gate", ["spaces off", "beta closed"])
async def test_a_closed_gate_refuses(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gate: str,
) -> None:
    """Each gate closes through its own input: the Spaces feature flag, the beta readiness."""
    client, project, lead, store = await _lead_with_spaces(
        client_for, db_uri, tmp_path, spaces_on=gate != "spaces off"
    )
    space = _space(store)
    if gate == "beta closed":
        monkeypatch.setattr(client._transport.app.state.factory, "_beta_ready", lambda: False)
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


async def test_a_gone_account_names_no_registration_for_a_space_owner(db_uri: str) -> None:
    """A deleted account is refused with real stored state. Through the gateway, a deleted
    owner's sessions are already not found, so the tool's own refusal is this helper's."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.spaces.access import account_space_registration
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    permissions = SqlAlchemyPermissionStore(db_uri)
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("carol@example.com", "hash")
    assert account_space_registration(permissions, "carol@example.com") is not None
    assert accounts.delete_user("carol@example.com") is True
    with pytest.raises(OmnigentError) as gone:
        account_space_registration(permissions, "carol@example.com")
    assert gone.value.code == ErrorCode.UNAUTHORIZED
