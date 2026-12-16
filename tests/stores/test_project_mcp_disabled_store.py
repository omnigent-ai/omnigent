"""A project's MCP disables live in its owner's preference row, apart from the project config."""

from __future__ import annotations

import threading
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.mcp_disabled_servers import DisabledServerWriteError, ServerKey
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.project_store.mcp_disabled import (
    PROJECT_MCP_DISABLED_MAX_ENTRIES,
    ProjectMcpDisabledLimitError,
    parse_project_mcp_disabled,
    project_mcp_disabled_key,
    serialize_project_mcp_disabled,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

OWNER = "owner@example.test"
BROWSER = ServerKey("claude", "browser")
TICKETS = ServerKey("codex", "tickets")


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


def _project(store: SqlAlchemyProjectStore, owner: str | None = OWNER) -> str:
    project_id = uuid.uuid4().hex
    store.create(project_id, f"project-{project_id[:6]}", owner)
    return project_id


def _preference_rows(store: SqlAlchemyProjectStore) -> dict[tuple[str, str], str]:
    with store._engine.connect() as connection:
        return {
            (user_id, key): value
            for user_id, key, value in connection.execute(
                select(SqlPreference.user_id, SqlPreference.key, SqlPreference.value)
            )
        }


def test_round_trip_keeps_other_preferences(store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store)
    store.save_order([project_id], user_id=OWNER)

    assert store.get_mcp_disabled(project_id, user_id=OWNER) == []
    assert store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=True) == [
        BROWSER
    ]
    plugin = ServerKey("claude", "files", "figma")
    store.set_mcp_disabled(project_id, user_id=OWNER, key=plugin, disabled=True)
    # Disabling twice and enabling an absent key are no-ops.
    store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=True)
    store.set_mcp_disabled(project_id, user_id=OWNER, key=TICKETS, disabled=False)
    assert store.get_mcp_disabled(project_id, user_id=OWNER) == [BROWSER, plugin]

    assert store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=False) == [
        plugin
    ]
    rows = _preference_rows(store)
    assert (OWNER, project_mcp_disabled_key(project_id)) in rows
    assert store.get_order(user_id=OWNER) == [project_id]


def test_owner_only_reads_and_writes(store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store)
    store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=True)

    assert store.get_mcp_disabled(project_id, user_id="other@example.test") is None
    assert (
        store.set_mcp_disabled(
            project_id, user_id="other@example.test", key=TICKETS, disabled=True
        )
        is None
    )
    assert store.get_mcp_disabled(uuid.uuid4().hex, user_id=OWNER) is None
    assert store.get_mcp_disabled(project_id, user_id=OWNER) == [BROWSER]


@pytest.mark.parametrize(
    "key",
    [
        ServerKey("claude", "omnigent"),
        ServerKey("codex", "tickets", "plugin"),
        ServerKey("claude", " "),
        ServerKey("claude", "bad\nname"),
    ],
)
def test_rejects_keys_no_harness_can_disable(
    store: SqlAlchemyProjectStore, key: ServerKey
) -> None:
    project_id = _project(store)
    with pytest.raises(DisabledServerWriteError):
        store.set_mcp_disabled(project_id, user_id=OWNER, key=key, disabled=True)


def test_config_update_without_mcp_data_keeps_disables(store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store)
    store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=True)

    store.update(project_id, user_id=OWNER, name="renamed", config={"harness": "claude-native"})
    store.update(project_id, user_id=OWNER, config={})

    assert store.get_mcp_disabled(project_id, user_id=OWNER) == [BROWSER]


def test_concurrent_single_key_writes_both_land(store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store)
    keys = [ServerKey("claude", f"server-{index}") for index in range(8)]
    barrier = threading.Barrier(len(keys))
    errors: list[BaseException] = []

    def disable(key: ServerKey) -> None:
        try:
            barrier.wait()
            store.set_mcp_disabled(project_id, user_id=OWNER, key=key, disabled=True)
        except BaseException as error:  # surfaced by the assertion below
            errors.append(error)

    threads = [threading.Thread(target=disable, args=(key,)) for key in keys]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert set(store.get_mcp_disabled(project_id, user_id=OWNER) or []) == set(keys)


def test_delete_removes_disables_for_a_plain_project(store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store, owner=None)
    store.set_mcp_disabled(project_id, user_id=None, key=TICKETS, disabled=True)
    assert (RESERVED_USER_LOCAL, project_mcp_disabled_key(project_id)) in _preference_rows(store)

    assert store.delete(project_id, user_id=None)

    assert (RESERVED_USER_LOCAL, project_mcp_disabled_key(project_id)) not in (
        _preference_rows(store)
    )
    assert store.resolve_mcp_disabled(project_id) is None


def test_resolve_reads_the_project_owner_with_two_primary_key_reads(
    store: SqlAlchemyProjectStore,
) -> None:
    project_id = _project(store)
    store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=True)

    with recorded_statements(engines=[store._engine]) as statements:
        assert store.resolve_mcp_disabled(project_id) == [BROWSER]
    assert len([text for text in statements if text.lstrip().upper().startswith("SELECT")]) == 2

    project = store.get(project_id, user_id=OWNER)
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.resolve_mcp_disabled(project_id, project=project) == [BROWSER]
    assert len([text for text in statements if text.lstrip().upper().startswith("SELECT")]) == 1


def test_unreadable_row_reads_as_no_disables(store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store)
    with Session(store._engine) as write, write.begin():
        upsert_preference_row(
            write,
            user_id=OWNER,
            key=project_mcp_disabled_key(project_id),
            value='{"version": 1, "disabled": [{"harness": "claude", "server": "omnigent"}',
        )
    assert store.get_mcp_disabled(project_id, user_id=OWNER) == []
    assert store.resolve_mcp_disabled(project_id) == []
    # The next write replaces the unreadable value instead of failing.
    assert store.set_mcp_disabled(project_id, user_id=OWNER, key=BROWSER, disabled=True) == [
        BROWSER
    ]


def test_document_revalidates_and_bounds_entries() -> None:
    stored = (
        '{"version": 1, "disabled": ['
        '{"harness": "claude", "server": "browser"},'
        '{"harness": "claude", "server": "browser"},'
        '{"harness": "claude", "server": "omnigent"},'
        '{"harness": "codex", "server": "x", "plugin": "p"},'
        '{"harness": "acp", "server": "y"}, "junk"]}'
    )
    assert parse_project_mcp_disabled(stored) == [BROWSER]
    assert parse_project_mcp_disabled('{"version": 2, "disabled": []}') == []
    assert parse_project_mcp_disabled(None) == []

    full = [
        ServerKey("claude", f"server-{index}") for index in range(PROJECT_MCP_DISABLED_MAX_ENTRIES)
    ]
    assert parse_project_mcp_disabled(serialize_project_mcp_disabled(full)) == full
    with pytest.raises(ProjectMcpDisabledLimitError):
        serialize_project_mcp_disabled([*full, BROWSER])
    with pytest.raises(ProjectMcpDisabledLimitError):
        serialize_project_mcp_disabled(
            [ServerKey("claude", f"{index:04d}" + "x" * 1000) for index in range(100)]
        )


def test_preference_key_fits_its_column() -> None:
    assert len(project_mcp_disabled_key("f" * 32)) == 53
    with pytest.raises(ValueError):
        project_mcp_disabled_key("x" * 108)
