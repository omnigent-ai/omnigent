"""Project sharing over ``project_shares``: who holds which level, and only while Factory is on."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    SqlProjectShare,
    current_workspace_id,
    workspace_scope,
)
from omnigent.entities import Project
from omnigent.factory import share_provider
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.stores.project_store.access import (
    LEVEL_READ,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
EDITOR = "editor@example.com"
VIEWER = "viewer@example.com"
# What an older server stored for a commenter; no longer a project level.
LEGACY_COMMENT_LEVEL = 5


@pytest.fixture
def provider(db_uri: str) -> SqlProjectShareProvider:
    return SqlProjectShareProvider(db_uri)


@pytest.fixture
def make_project(db_uri: str) -> Any:
    projects = SqlAlchemyProjectStore(db_uri)
    settings = SqlAlchemyFactorySettingsStore(db_uri)

    def make(*, factory_on: bool = True, owner: str | None = OWNER) -> Project:
        project_id = uuid.uuid4().hex
        projects.create(project_id, f"P {project_id[:6]}", owner)
        if factory_on:
            settings.update(project_id, actor_user_id=owner, changes={"enabled": True})
        project = projects.get(project_id, user_id=owner)
        assert project is not None
        return project

    return make


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


def test_grant_pages_are_capped_and_resume_without_losing_a_share(
    provider: SqlProjectShareProvider, make_project: Any
) -> None:
    """Grant pagination enforces its public cap and resumes after the last returned row."""
    project = make_project()
    users = [
        f"reader-{index:03d}@example.test" for index in range(share_provider.SHARE_PAGE_MAX + 1)
    ]
    with provider._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectShare),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "project_id": project.id,
                    "user_id": user,
                    "level": LEVEL_READ,
                    "created_at": 0,
                }
                for user in users
            ],
        )
    first = provider.grants(project, after=None, limit=share_provider.SHARE_PAGE_MAX + 10)
    assert len(first.items) == share_provider.SHARE_PAGE_MAX
    assert first.next_cursor == users[-2]
    rest = provider.grants(project, after=first.next_cursor, limit=share_provider.SHARE_PAGE_MAX)
    assert [grant.user_id for grant in first.items + rest.items] == users
    assert rest.next_cursor is None
