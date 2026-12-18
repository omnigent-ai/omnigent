"""The Lead's home_space_set tool: who may link a Space to the Home tab, and which Space."""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent import debug_logging as dl
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.home_space import link_home_space
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.factory.tools import TOOLS, parse_tool_arguments
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.space_store.local import LocalSpaceStore
from tests._helpers.statements import recorded_statements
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
) -> None:
    """A project read while A was linked, then the owner's own change to B: the receipt
    names B, the Space the write actually replaced."""
    client, project_id, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    first, owner_pick, chosen = _space(store, "a"), _space(store, "b"), _space(store, "c")
    factory = client._transport.app.state.factory
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id=ALICE, changes={"home_space_id": first})
    stale = factory.project(project_id)
    settings.update(project_id, actor_user_id=ALICE, changes={"home_space_id": owner_pick})
    caller = FactoryCaller(
        user_id=ALICE,
        project=stale,
        level=LEVEL_MANAGE,
        source_session_id=lead[ORCHESTRATION_SOURCE_HEADER],
    )
    result = link_home_space(
        factory,
        caller,
        stale,
        space_id=chosen,
        space_store=store,
        spaces_on=True,
        registration=None,
    )
    assert result["previous_home_space_id"] == owner_pick
    assert _linked(client, project_id) == chosen


async def test_the_call_reads_the_project_once_before_the_locked_write(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    """Three project reads, no more: the gateway's session gate, the call's caller and the
    settings write under its lock. Authorizing the Lead reuses the caller's project."""
    client, _, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    with recorded_statements(db_uri) as statements:
        failed, result = await _call(client, lead, "home_space_set", space_id=space)
    assert not failed, result
    reads = [sql for sql in statements if re.search(r"\bFROM projects\b", sql)]
    assert len(reads) == 3, reads
    # One read of the owner's account serves registration and validity; the write's own
    # validation under the lock is a different statement.
    accounts = [
        sql
        for sql in statements
        if sql.lstrip().startswith("SELECT")
        and "users.created_at" in sql
        and "users.deleted_at" in sql
    ]
    assert len(accounts) == 1, accounts


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"space_id": None},
        {"space_id": ""},
        {"space_id": "Not A Space!"},
        {"space_id": "a" * 65},
        {"space_id": "overview_1", "unlink": True},
    ],
    ids=["missing", "null", "empty", "malformed", "too long", "extra key"],
)
def test_the_tool_takes_only_a_space_id_and_cannot_unlink(arguments: dict[str, Any]) -> None:
    tool = next(tool for tool in TOOLS if tool.name == "home_space_set")
    assert tool.arguments.model_json_schema()["required"] == ["space_id"]
    assert parse_tool_arguments("home_space_set", {"space_id": "overview_1"}) is not None
    with pytest.raises(OmnigentError, match="Invalid arguments"):
        parse_tool_arguments("home_space_set", arguments)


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
) -> None:
    """The database fails when the real sharing provider reads grants."""
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    space = _space(store)
    engine = get_or_create_engine(db_uri)

    def fail_grant_reads(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if "project_shares" in statement:
            raise RuntimeError("database unavailable")

    sa.event.listen(engine, "before_cursor_execute", fail_grant_reads)
    try:
        failed, message = await _call(
            client, lead, "home_space_set", parse_json=False, space_id=space
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_grant_reads)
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
    """Each gate closes through its own input: the Spaces flag, the deployment's beta readiness."""
    client, project, lead, store = await _lead_with_spaces(
        client_for, db_uri, tmp_path, spaces_on=gate != "spaces off"
    )
    space = _space(store)
    if gate == "beta closed":
        client._transport.app.state.factory_beta_ready = lambda: False
    failed, message = await _call(client, lead, "home_space_set", parse_json=False, space_id=space)
    assert failed and "Spaces aren't available" in message, message
    assert _linked(client, project) is None


def _link(client: Any, project: str, lead: dict[str, str], store: Any, space_id: str) -> Any:
    """Link through the service with the real stores, as the tool does after authorizing."""
    factory = client._transport.app.state.factory
    stored = factory.project(project)
    caller = FactoryCaller(
        user_id=ALICE,
        project=stored,
        level=LEVEL_MANAGE,
        source_session_id=lead[ORCHESTRATION_SOURCE_HEADER],
    )
    return link_home_space(
        factory,
        caller,
        stored,
        space_id=space_id,
        space_store=store,
        spaces_on=True,
        registration=None,
    )


@pytest.mark.parametrize("kind", ["missing", "not owned", "template", "unpublished"])
async def test_the_space_must_be_the_owners_published_non_template(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    kind: str,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    good = _space(store)
    _link(client, project, lead, store, good)
    space = {
        "missing": NO_SPACE,
        "not owned": _space(store, owner=BOB),
        "template": _space(store, template=True),
        "unpublished": _space(store, published=False),
    }[kind]
    with pytest.raises(OmnigentError, match="published Space of the owner's"):
        _link(client, project, lead, store, space)
    assert _linked(client, project) == good


async def test_a_space_owned_under_an_earlier_registration_is_refused(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    """The owner is a registered account; a Space under the same user ID's earlier
    registration is another account's."""
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.spaces.access import account_space_registration
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
    factory = client._transport.app.state.factory
    owner = "erin@example.com"
    SqlAlchemyAccountStore(db_uri).create_user_with_password(owner, "hash")
    registration = account_space_registration(SqlAlchemyPermissionStore(db_uri), owner)
    assert registration is not None
    earlier = store.create(owner, "old overview", owner_registration="r1")
    current = store.create(owner, "overview", owner_registration=registration)
    for space in (earlier, current):
        _state(store, space.id).create("publication", "current", {"revision_id": "r1"}, "p", owner)
    stored = replace(factory.project(project), user_id=owner)
    caller = FactoryCaller(
        user_id=owner,
        project=stored,
        level=LEVEL_MANAGE,
        source_session_id=lead[ORCHESTRATION_SOURCE_HEADER],
    )

    def link(space_id: str) -> Any:
        return link_home_space(
            factory,
            caller,
            stored,
            space_id=space_id,
            space_store=store,
            spaces_on=True,
            registration=registration,
        )

    with pytest.raises(OmnigentError, match="published Space of the owner's"):
        link(earlier.id)
    # The current registration's Space passes the ownership check; only the real project's
    # own owner, who is someone else here, stops the write.
    with pytest.raises(OmnigentError) as stopped:
        link(current.id)
    assert "published Space" not in stopped.value.message
    assert _linked(client, project) is None
