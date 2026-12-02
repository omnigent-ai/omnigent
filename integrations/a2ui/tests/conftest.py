"""Fixtures for the omnigent-a2ui tests: a migrated SQLite database and the real app.

These tests live outside core ``tests/``, so they bring their own small fixtures
rather than inheriting the core conftests.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

A2UI_ON = {FEATURES_ENV_VAR: "a2ui"}


@pytest.fixture(scope="session")
def _migrated_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A database migrated once per worker, copied for each test."""
    directory = tmp_path_factory.mktemp("a2ui-db-template")
    source, template = directory / "source.db", directory / "template.db"
    get_or_create_engine(f"sqlite:///{source}")
    # SQLite backup includes committed WAL contents without copying sidecars.
    with (
        contextlib.closing(sqlite3.connect(source)) as src,
        contextlib.closing(sqlite3.connect(template)) as dst,
    ):
        src.backup(dst)
    clear_engine_cache()
    return template


@pytest.fixture()
def db_uri(tmp_path: Path, _migrated_template: Path) -> Iterator[str]:
    """A fresh migrated SQLite database for one test."""
    path = tmp_path / "test.db"
    shutil.copyfile(_migrated_template, path)
    yield f"sqlite:///{path}"
    clear_engine_cache()


def _app(db_uri: str, tmp_path: Path, **kwargs: Any) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        feature_flags=resolve_feature_flags(A2UI_ON),
        **kwargs,
    )


@pytest.fixture()
def app(db_uri: str, tmp_path: Path) -> FastAPI:
    """The real single-user app, with the ``a2ui`` feature on."""
    return _app(db_uri, tmp_path)


@pytest.fixture()
def auth_app(db_uri: str, tmp_path: Path) -> FastAPI:
    """The real app with header auth and session permissions, ``a2ui`` on."""
    return _app(
        db_uri,
        tmp_path,
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )


@pytest_asyncio.fixture()
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture()
async def auth_client(auth_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as client:
        yield client
