"""The router session a Home space routes its actions to, on the production runtime."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from omnigent.factory.home_router import home_space_router_session
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.home_space import (
    ALICE,
    BOB,
    as_user,
    home_project,
    home_space_app,
    share_project,
    share_session,
)
from tests._helpers.statements import recorded_statements
from tests.server.conftest import mock_llm, runtime_init  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def linked(runtime_init: None, db_uri: str, tmp_path: Path):  # noqa: F811
    app = home_space_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=as_user(ALICE)
    ) as client:
        ids = await home_project(client, app, db_uri)
        yield app, ids


def _resolve(app, ids, viewer: str = ALICE, space: str | None = None) -> str | None:
    return home_space_router_session(
        app.state.factory, ids["project"], space or ids["space"], viewer
    )


async def test_the_linked_space_routes_to_the_live_lead_session(linked, db_uri: str) -> None:
    app, ids = linked
    with recorded_statements(db_uri) as statements:
        routed = _resolve(app, ids)
    assert routed == ids["lead"]
    # One successful lookup reads each record once: the project row, its grants page, the Lead's
    # identity row, then the router session's conversation with its metadata and labels.
    reads = [s for s in statements if not s.startswith("PRAGMA")]
    assert [_table(s) for s in reads] == [
        "projects",
        "project_shares",
        "project_identities",
        "conversations",
        "omnigent_conversation_metadata",
        "conversation_labels",
    ]


def _table(statement: str) -> str:
    """The table a SELECT reads first."""
    return re.search(r"FROM (\w+)", statement).group(1)


async def test_flag_off_resolves_nothing_and_runs_no_statement(
    runtime_init: None,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    app = home_space_app(db_uri, tmp_path, features="spaces")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=as_user(ALICE)
    ) as client:
        ids = await home_project(client, app, db_uri)
    with recorded_statements(db_uri) as statements:
        routed = _resolve(app, ids)
    assert routed is None
    assert [s for s in statements if not s.startswith("PRAGMA")] == []


async def test_a_viewer_other_than_the_owner_reads_only_the_project_row(
    linked, db_uri: str
) -> None:
    app, ids = linked
    with recorded_statements(db_uri) as statements:
        assert _resolve(app, ids, viewer=BOB) is None
    reads = [s for s in statements if not s.startswith("PRAGMA")]
    assert len(reads) == 1 and "FROM projects" in reads[0]


async def test_a_space_that_is_not_the_home_space_reads_no_grants_or_router(
    linked, db_uri: str
) -> None:
    app, ids = linked
    other = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
    with recorded_statements(db_uri) as statements:
        assert _resolve(app, ids, space=other) is None
    reads = [s for s in statements if not s.startswith("PRAGMA")]
    assert len(reads) == 1 and "FROM projects" in reads[0]


async def test_a_project_shared_with_an_editor_is_not_routed(linked, db_uri: str) -> None:
    app, ids = linked
    share_project(db_uri, ids["project"], BOB, LEVEL_EDIT)
    assert _resolve(app, ids) is None


async def test_a_closed_lead_session_is_not_routed(linked, db_uri: str) -> None:
    app, ids = linked
    SqlAlchemyConversationStore(db_uri).set_labels(
        ids["lead"], {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE}
    )
    assert _resolve(app, ids) is None


async def test_a_session_shared_with_an_editor_still_resolves_here(linked, db_uri: str) -> None:
    # Session eligibility is the session check's job (see the route test); the resolver only
    # chooses the router.
    app, ids = linked
    share_session(db_uri, ids["lead"], BOB, LEVEL_EDIT)
    assert _resolve(app, ids) == ids["lead"]
