"""Shared fixtures for store tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore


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


# Shared validators, decoders and wrappers run once, at the layer that owns
# them; the space-store volume matrix keeps the cases whose outcome depends
# on the backend's own layout.
_SPACE_STORE_LOCAL_ONLY = frozenset(
    {
        "test_malformed_ids_name_no_space",
        "test_unsafe_paths_are_refused",
        "test_metadata_with_the_wrong_shape_is_corrupt",
        "test_a_user_id_holding_a_separator_never_names_another_registrations_files",
        "test_batch_reads_forward_through_a_prefix",
        # The shared codec matrix, unchanged by the backend.
        "test_corrupt_and_oversized_files_fail_closed",
    }
)
# Cases whose local variant repeats existing local coverage; only the
# volume side carries new evidence.
_SPACE_STORE_VOLUME_ONLY = frozenset(
    {
        "test_owned_spaces_page_through_with_no_stale_markers",
    }
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the shared space-store contract's validator cases local-only."""
    deselected: list[pytest.Item] = []
    for item in items:
        if Path(item.fspath).name != "test_space_store.py":
            continue
        callspec = getattr(item, "callspec", None)
        if callspec is None:
            continue
        backend = callspec.params.get("case")
        name = getattr(item, "originalname", item.name)
        if backend == "volume" and name in _SPACE_STORE_LOCAL_ONLY:
            deselected.append(item)
        if backend == "local" and name in _SPACE_STORE_VOLUME_ONLY:
            deselected.append(item)
    if deselected:
        kept = [item for item in items if item not in deselected]
        config.hook.pytest_deselected(items=deselected)
        items[:] = kept
