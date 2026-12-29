"""A real server with Factory and Spaces on, for a Factory project whose Home space is linked.

The project has its Lead, whose live session is the router, and the Space is owned by the
project's owner. Only the production stores are used, so the Factory and Spaces paths run as
they do in production.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.utils import get_or_create_engine
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.server.helpers import create_test_session

ALICE = "alice@example.com"
BOB = "bob@example.com"


def home_space_app(db_uri: str, tmp_path: Path, features: str = "factory,spaces") -> FastAPI:
    """The server with Factory and Spaces as *features* names them (Factory off when omitted)."""
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        space_store=LocalSpaceStore(str(tmp_path / "spaces")),
        project_store=SqlAlchemyProjectStore(db_uri),
        project_access_provider=SqlProjectShareProvider(db_uri),
    )


def as_user(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


async def home_project(
    client: httpx.AsyncClient, app: FastAPI, db_uri: str, *, name: str = "Board"
) -> dict[str, str]:
    """A Factory project owned by ALICE with its Lead's session live, and a Space it links as
    the Home space. Returns the project, Lead session and Space IDs."""
    created = await client.post(
        "/v1/projects",
        json={"name": name, "config": {"host_type": "managed"}},
        headers=as_user(ALICE),
    )
    assert created.status_code == 200, created.text
    project = created.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"enabled": True}
    )
    lead_session = (await create_test_session(client))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_conversation_project(lead_session, project)
    conversations.set_labels(lead_session, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert app.state.factory.identities.set_active_session(
        project, LEAD_IDENTITY_UUID, lead_session
    )
    space = (await client.post("/v1/spaces", json={"name": "Home"}, headers=as_user(ALICE))).json()
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=ALICE, changes={"home_space_id": space["id"]}
    )
    return {"project": project, "lead": lead_session, "space": space["id"]}


def share_project(db_uri: str, project: str, user: str, level: int) -> None:
    """Grant *user* *level* on *project* through the production sharing provider."""
    row = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    assert row is not None
    SqlProjectShareProvider(db_uri).grant(row, user, level, actor=ALICE)


def share_session(db_uri: str, session_id: str, user: str, level: int) -> None:
    SqlAlchemyPermissionStore(db_uri).grant(user, session_id, level)


def files_by_content(root: Path) -> dict[str, bytes]:
    """Every stored file under *root* with its bytes, to show a read changed nothing."""
    return {str(path): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


@contextlib.contextmanager
def one_shot_fault(
    db_uri: str, table: str, *, after: str | None = None
) -> Iterator[dict[str, bool]]:
    """Fail the next SELECT from *table* in the database driver, once, while armed.

    With *after*, a regex, the fault arms itself once a statement matching it runs. The
    fault is raised by SQLAlchemy's execution event on the server's own engine, so the
    request sees the storage error the production read would see.
    """
    state = {"armed": False}
    reads = re.compile(rf"\bFROM\s+{table}\b")
    arms = re.compile(after) if after is not None else None

    def before_execute(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if arms is not None and arms.search(statement):
            state["armed"] = True
            return
        if state["armed"] and statement.lstrip().upper().startswith("SELECT"):
            if reads.search(statement):
                state["armed"] = False
                raise RuntimeError(f"synthetic driver fault reading {table}")

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", before_execute)
    try:
        yield state
    finally:
        sa.event.remove(engine, "before_cursor_execute", before_execute)
