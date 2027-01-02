"""Shared fixtures for store tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

requires_sqlite_d1_simulation = pytest.mark.skipif(
    not (os.environ.get("OMNIGENT_TEST_DB_URI") or "sqlite").startswith("sqlite"),
    reason="D1 bind-limit simulation requires SQLite",
)


@pytest.fixture()
def agent_store(db_uri: str) -> SqlAlchemyAgentStore:
    """
    :returns: A SqlAlchemyAgentStore backed by the test database.
    """
    return SqlAlchemyAgentStore(db_uri)


@pytest.fixture()
def policy_store(db_uri: str) -> SqlAlchemyPolicyStore:
    """
    :returns: A SqlAlchemyPolicyStore backed by the test database.
    """
    return SqlAlchemyPolicyStore(db_uri)


@pytest.fixture()
def conversation_store(db_uri: str) -> SqlAlchemyConversationStore:
    """
    :returns: A SqlAlchemyConversationStore backed by the test database.
    """
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture()
def split_db_conversation_store(tmp_path: Path) -> SqlAlchemyConversationStore:
    """
    :returns: A SqlAlchemyConversationStore with two separate SQLite databases
        (Omnigent DB + AP/conversations DB) to exercise split-DB routing.
    """
    omnigent_uri = f"sqlite:///{tmp_path}/omnigent.db"
    conv_uri = f"sqlite:///{tmp_path}/conversations.db"
    return SqlAlchemyConversationStore(omnigent_uri, conv_uri)


@pytest.fixture()
def artifact_store(tmp_path: Path) -> LocalArtifactStore:
    """
    :returns: A LocalArtifactStore in a temp directory.
    """
    return LocalArtifactStore(str(tmp_path / "artifacts"))


@pytest.fixture(autouse=True)
def _close_volume_stores() -> Iterator[None]:
    """Close every volume space store a test made through the fake's factory."""
    yield
    from tests.stores import fake_databricks_files as fake_module

    while fake_module.OPEN_STORES:
        fake_module.OPEN_STORES.pop().close()
