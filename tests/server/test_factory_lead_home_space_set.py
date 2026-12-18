"""The Lead's home_space_set tool: who may link a Space to the Home tab, and which Space."""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent import debug_logging as dl
from omnigent.db.db_models import SqlUser
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_READ
from omnigent.spaces.access import account_space_registration
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.space_store.local import LocalSpaceStore
from tests._helpers.space_seed import published_space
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


async def test_the_lead_links_and_replaces_the_owners_published_space_and_the_call_is_audited(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client, project, lead, store = await _lead_with_spaces(client_for, db_uri, tmp_path)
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
        assert reads(r"\bFROM projects\b") == 3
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
        dl.close_debug_log_sink()
    audited = _tool_audit(rows)
    assert [(a["space_id"], a["previous_space_id"]) for a in audited] == [
        (first, ""),
        (second, first),
    ]
    assert {a["source_session_id"] for a in audited} == {lead[ORCHESTRATION_SOURCE_HEADER]}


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
    # A Lead session the Lead identity has moved on from is stale. A new session replaces it
    # (the side chat label is cleared so only the replacement is in question).
    factory.conversation_store.delete_label(source, SIDE_CHAT_SOURCE_LABEL_KEY)
    replacement = _agent_in(db_uri, project)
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
