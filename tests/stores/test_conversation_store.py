"""Tests for SqlAlchemyConversationStore."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import bindparam, event, text
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.exc import DBAPIError, MultipleResultsFound, OperationalError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationItem
from omnigent.db.enum_codecs import encode_item_status, encode_item_type
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import (
    CompactionData,
    Conversation,
    ErrorData,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
    ReasoningData,
    ResourceEventData,
)
from omnigent.errors import OmnigentError, StaleCursorError
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.session_import import (
    IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY,
    IMPORT_SOURCE_LABEL_KEY,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL, record_expired_automatic
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    MAX_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    PROJECT_IDENTITY_LABEL_KEY,
    RETIRED_PROJECT_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    STARTUP_FAILURE_LABEL_PREFIX,
    STARTUP_FAILURE_SETTLED_BY_LABEL,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    ConversationUpdateResult,
    LabelChange,
    project_cleanup_launch_withdrawn,
)
from omnigent.stores.conversation_store.activity_error import (
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    _MAX_EXTERNAL_ID_PROBES,
    SqlAlchemyConversationStore,
    _external_session_probe,
)
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import is_write_statement, recorded_statements

_SEARCHER = "searcher@example.com"


def _grant_search_access(db_uri: str, *conversation_ids: str) -> None:
    """Grant ``_SEARCHER`` read access so content search can return these conversations."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    for conversation_id in conversation_ids:
        permissions.grant(_SEARCHER, conversation_id, LEVEL_READ)


# ── CRUD ──────────────────────────────────────────────


class _CommitSerializationFailure(Exception):
    """Synthetic CockroachDB serialization failure."""

    sqlstate = "40001"


class _RetryOnceMaker:
    """Wrap a real maker and inject one failure before its first commit."""

    def __init__(self, delegate: Any) -> None:
        """Create a CockroachDB-shaped maker around a real test session."""
        self.engine = MagicMock()
        self.engine.dialect.name = "cockroachdb"
        self.query_name_prefix = delegate.query_name_prefix
        self._delegate = delegate
        self.attempts = 0

    @contextmanager
    def __call__(self, query_name: str) -> Iterator[Session]:
        """Roll back the first attempt, then allow the second to commit."""
        with self._delegate(query_name) as session:
            yield session
            self.attempts += 1
            if self.attempts == 1:
                raise DBAPIError("commit", {}, _CommitSerializationFailure(), False)


def test_fork_drops_import_provenance_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An imported session's fork must not claim the same source identity."""
    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id,
        {
            IMPORT_SOURCE_LABEL_KEY: "claude",
            IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY: "source-id",
            "kept": "yes",
        },
    )
    conversation_store.set_session_todos(
        source.id, [{"content": "fork", "status": "pending", "activeForm": "forking"}]
    )

    fork = conversation_store.fork_conversation(source.id)

    assert fork.labels["kept"] == "yes"
    assert IMPORT_SOURCE_LABEL_KEY not in fork.labels
    assert IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY not in fork.labels


def test_a_label_write_requiring_its_conversation_writes_nothing_once_it_is_gone(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Labels have no foreign key, so the plain write leaves an orphan; the required one
    refuses."""
    from omnigent.stores.conversation_store import ConversationNotFoundError

    gone = conversation_store.create_conversation()
    asyncio.run(conversation_store.delete_conversation(gone.id))

    with pytest.raises(ConversationNotFoundError):
        conversation_store.set_labels(gone.id, {"k": "v"}, require_conversation=True)
    assert conversation_store.get_labels(gone.id, ("k",)) == {}
    live = conversation_store.create_conversation()
    conversation_store.set_labels(live.id, {"k": "v"}, require_conversation=True)
    assert conversation_store.get_labels(live.id, ("k",)) == {"k": "v"}


@pytest.mark.parametrize("value", ["new", None])
def test_replace_label_if_changes_only_the_expected_value(
    conversation_store: SqlAlchemyConversationStore, value: str | None
) -> None:
    """A writer undoing its own label never overwrites a later writer's."""
    source = conversation_store.create_conversation()
    conversation_store.set_labels(source.id, {"k": "mine"})

    assert not conversation_store.replace_label_if(source.id, "k", expected="theirs", value=value)
    assert conversation_store.get_conversation(source.id).labels["k"] == "mine"
    assert conversation_store.replace_label_if(source.id, "k", expected="mine", value=value)
    assert conversation_store.get_conversation(source.id).labels.get("k") == value
    assert not conversation_store.replace_label_if(source.id, "absent", expected="x", value="y")


def test_startup_cleanup_deletes_only_bounded_failure_keys(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    source = store.create_conversation()
    kept = {"kept": "yes", f"{STARTUP_FAILURE_LABEL_PREFIX}unrelated": "keep"}
    deletes: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("DELETE FROM conversation_labels"):
            deletes.append((statement, parameters))

    for settle in (False, True):
        store.set_labels(
            source.id,
            {
                STARTUP_LABEL: "failed",
                **dict.fromkeys(STARTUP_FAILURE_DETAIL_LABEL_KEYS, "failure"),
                **kept,
            },
        )
        event.listen(store._conv_engine, "before_cursor_execute", capture)
        try:
            if settle:
                store.settle_pending_inputs(source.id)
            else:
                store.set_labels(source.id, {STARTUP_LABEL: "pending"})
        finally:
            event.remove(store._conv_engine, "before_cursor_execute", capture)
        labels = store.get_conversation(source.id).labels
        assert not (set(labels) & set(STARTUP_FAILURE_DETAIL_LABEL_KEYS))
        assert all(labels[key] == value for key, value in kept.items())
        assert labels.get(STARTUP_LABEL) == (None if settle else "pending")
        assert len(deletes) == 1
        statement, parameters = deletes.pop()
        expected_keys = (
            (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
            if settle
            else STARTUP_FAILURE_DETAIL_LABEL_KEYS
        )
        assert " IN (" in statement and " LIKE " not in statement
        assert len(parameters) == len(expected_keys) + 2
        values = parameters.values() if isinstance(parameters, dict) else parameters
        assert set(expected_keys).issubset(values)
        if store._conv_engine.dialect.name == "sqlite":
            plan = _explain_driver(store, statement, parameters)
            assert "workspace_id=? AND conversation_id=? AND key=?" in plan, plan


# Saving an input also creates its previously absent label, on every store dialect.
def test_a_saved_input_writes_its_absent_label_in_the_same_transaction(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    source = conversation_store.create_conversation()
    pending = NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        stable_id="a" * 32,
        status="in_progress",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "Hi"}]),
    )
    conversation_store.append(
        source.id, [pending], label_change=LabelChange("k", lambda previous: previous or "set")
    )
    assert conversation_store.get_conversation(source.id).labels["k"] == "set"
    assert len(conversation_store.list_pending_inputs(source.id)) == 1


def test_replace_label_if_can_require_the_label_to_be_absent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``expected=None`` sets a label only if no writer has set it yet."""
    source = conversation_store.create_conversation()

    assert conversation_store.replace_label_if(source.id, "k", expected=None, value="first")
    assert not conversation_store.replace_label_if(source.id, "k", expected=None, value="second")
    assert conversation_store.get_conversation(source.id).labels["k"] == "first"
    with pytest.raises(ValueError, match="expected value or a new value"):
        conversation_store.replace_label_if(source.id, "other", expected=None, value=None)


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
@pytest.mark.parametrize("legacy_bytes", [False, True], ids=["legacy-text", "legacy-bytes"])
def test_role_init_compares_decoded_legacy_launch_args(
    request: pytest.FixtureRequest, store_fixture: str, legacy_bytes: bool
) -> None:
    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    store = request.getfixturevalue(store_fixture)
    original_args = ["--permission-mode", "auto"]
    narrowed_args = ["--permission-mode", "plan"]
    source = store.create_conversation(labels={"mode": "old"})
    legacy = json.dumps(original_args, separators=(",", ":"))
    # Untyped SQL preserves the historical value without CompressedText framing.
    with store._engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE omnigent_conversation_metadata SET terminal_launch_args = :args "
                "WHERE workspace_id = :workspace AND id = :id"
            ).bindparams(bindparam("id", type_=SqlConversationMetadata.id.type)),
            {
                "args": legacy.encode("utf-8") if legacy_bytes else legacy,
                "workspace": current_workspace_id(),
                "id": source.id,
            },
        )

    assert not store.set_labels_if_match(
        source.id,
        {"mode": "old"},
        {"mode": "init"},
        terminal_launch_args=narrowed_args,
        expected_terminal_launch_args=narrowed_args,
    )
    unchanged = store.get_conversation(source.id)
    assert unchanged is not None
    assert unchanged.terminal_launch_args == original_args
    assert unchanged.labels["mode"] == "old"
    assert store.set_labels_if_match(
        source.id,
        {"mode": "old"},
        {"mode": "init"},
        terminal_launch_args=narrowed_args,
        expected_terminal_launch_args=original_args,
    )
    saved = store.get_conversation(source.id)
    assert saved is not None
    assert saved.terminal_launch_args == narrowed_args
    assert saved.labels["mode"] == "init"


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
@pytest.mark.parametrize("failure", ["metadata-commit", "label-commit", "label-conflict"])
def test_role_init_launch_args_commit_before_labels(
    request: pytest.FixtureRequest,
    store_fixture: str,
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.factory.role_launch import role_permission_args

    store = request.getfixturevalue(store_fixture)
    original_args = role_permission_args("claude-native", "auto")
    narrowed_args = role_permission_args("claude-native", "plan")
    source = store.create_conversation(labels={"mode": "old"}, terminal_launch_args=original_args)
    if failure == "label-conflict":
        store.set_labels(source.id, {"mode": "newer"})
    else:
        maker_name = (
            "_session_immediate" if failure == "metadata-commit" else "_conv_session_immediate"
        )
        original = getattr(store, maker_name)

        @contextmanager
        def fail_commit(operation: str) -> Iterator[Session]:
            with original(operation) as session:
                yield session
                raise RuntimeError("commit failed")

        monkeypatch.setattr(
            store,
            maker_name,
            MagicMock(
                side_effect=fail_commit,
                engine=original.engine,
                query_name_prefix=original.query_name_prefix,
            ),
        )

    def initialize() -> bool:
        return store.set_labels_if_match(
            source.id,
            {"mode": "old"},
            {"mode": "init"},
            terminal_launch_args=narrowed_args,
            expected_terminal_launch_args=original_args,
        )

    if failure == "label-conflict":
        assert not initialize()
    else:
        with pytest.raises(RuntimeError, match="commit failed"):
            initialize()
    saved = store.get_conversation(source.id)
    assert saved is not None
    assert saved.terminal_launch_args == (
        original_args if failure == "metadata-commit" else narrowed_args
    )
    assert saved.labels["mode"] == ("newer" if failure == "label-conflict" else "old")


def test_swap_label_returns_the_value_it_replaced(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous value comes from the write itself, even when another writer gets in first."""
    source = conversation_store.create_conversation()
    conversation_store.set_labels(source.id, {"unrelated": "x"})
    assert conversation_store.swap_label(source.id, "k", "a") is None
    assert conversation_store.swap_label(source.id, "k", "b") == "a"
    # A keyed read returns the named labels only, whatever else the conversation carries.
    assert conversation_store.get_labels(source.id, ("k", "absent")) == {"k": "b"}
    assert conversation_store.get_labels("f" * 32, ("k",)) == {}

    read = conversation_store.get_labels
    reads: list[tuple[str, ...]] = []

    def read_then_lose_the_race(conversation_id: str, keys: tuple[str, ...]) -> Any:
        reads.append(keys)
        labels = read(conversation_id, keys)
        if len(reads) == 1:
            conversation_store.set_labels(conversation_id, {"k": "c"})
        return labels

    def whole_conversation_read(conversation_id: str) -> Any:
        raise AssertionError("a label swap must not load every label")

    with monkeypatch.context() as patched:
        patched.setattr(conversation_store, "get_labels", read_then_lose_the_race)
        patched.setattr(conversation_store, "get_conversation", whole_conversation_read)
        assert conversation_store.swap_label(source.id, "k", "d") == "c"

    assert reads == [("k",), ("k",)]
    assert conversation_store.get_conversation(source.id).labels["k"] == "d"


def test_swap_label_gives_up_on_a_label_that_keeps_changing(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = conversation_store.create_conversation()
    read = conversation_store.get_labels
    writes = iter(range(100))

    def read_then_lose_the_race(conversation_id: str, keys: tuple[str, ...]) -> Any:
        labels = read(conversation_id, keys)
        conversation_store.set_labels(conversation_id, {"k": f"other-{next(writes)}"})
        return labels

    monkeypatch.setattr(conversation_store, "get_labels", read_then_lose_the_race)

    with pytest.raises(RuntimeError, match="kept changing"):
        conversation_store.swap_label(source.id, "k", "mine")
    assert conversation_store.get_conversation(source.id).labels["k"].startswith("other-")


@pytest.mark.parametrize("initial_run", [None, "d" * 32])
@pytest.mark.parametrize(
    ("settlements", "expected"),
    [
        ((("a", "rollback"), ("b", "rollback"), ("c", "rollback")), None),
        ((("c", "rollback"), ("b", "rollback"), ("a", "rollback")), None),
        ((("b", "rollback"), ("a", "rollback"), ("c", "rollback")), None),
        ((("b", "commit"), ("a", "rollback"), ("c", "rollback")), "b"),
        ((("b", "commit"), ("c", "rollback"), ("a", "commit")), "b"),
        ((("c", "commit"), ("b", "rollback"), ("a", "rollback")), "c"),
    ],
)
def test_overlapping_run_attempts_preserve_the_last_sent_run(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    initial_run: str | None,
    settlements: tuple[tuple[str, Literal["commit", "rollback"]], ...],
    expected: str | None,
) -> None:
    """Separate replicas settle overlapping attempts without reviving an unsent run."""
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )

    session_id = conversation_store.create_conversation().id
    if initial_run is not None:
        conversation_store.set_labels(session_id, {SCHEDULED_TASK_RUN_LABEL_KEY: initial_run})
    for run in "abc":
        for _ in range(2):
            SqlAlchemyConversationStore(db_uri).update_scheduled_run_label(
                session_id, run * 32, action="begin"
            )
    for run, action in settlements:
        for _ in range(2):
            SqlAlchemyConversationStore(db_uri).update_scheduled_run_label(
                session_id, run * 32, action=action
            )

    labels = conversation_store.get_conversation(session_id).labels
    assert labels.get(SCHEDULED_TASK_RUN_LABEL_KEY) == (expected * 32 if expected else initial_run)
    assert not any(key.startswith(SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX) for key in labels)


def test_fork_drops_the_run_interruption_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork is a new run, so the source's interrupted turn must not list it in the Inbox."""
    from omnigent.stores.conversation_store import RUN_INTERRUPTED_AT_LABEL_KEY

    source = conversation_store.create_conversation()
    conversation_store.set_labels(source.id, {RUN_INTERRUPTED_AT_LABEL_KEY: "1700000000"})

    fork = conversation_store.fork_conversation(source.id)

    assert RUN_INTERRUPTED_AT_LABEL_KEY not in fork.labels


def test_fork_drops_the_chrome_browser_desktop_binding(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork is a new session; its owner binds it to a desktop separately."""
    from omnigent.chrome_browser_desktop_binding import (
        CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
        new_desktop_binding,
    )

    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id, {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: new_desktop_binding("device-1")}
    )

    fork = conversation_store.fork_conversation(source.id)

    assert CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY not in fork.labels


@pytest.mark.parametrize("forked_by_owner", [None, True, False])
def test_fork_reads_no_grants_to_decide_its_provenance(
    conversation_store: SqlAlchemyConversationStore, forked_by_owner: bool | None
) -> None:
    """The caller decides ownership by key; the fork never scans the source's grants."""
    from omnigent.chrome_browser_desktop_binding import FOREIGN_INPUT_LABEL_KEY
    from tests._helpers.statements import recorded_statements

    source = conversation_store.create_conversation()

    with recorded_statements(engines=[conversation_store._engine]) as statements:
        fork = conversation_store.fork_conversation(
            source.id, created_by="reader", forked_by_owner=forked_by_owner
        )

    assert not [statement for statement in statements if "session_permissions" in statement]
    assert (FOREIGN_INPUT_LABEL_KEY in fork.labels) is (forked_by_owner is False)


@pytest.mark.parametrize("forked_by_owner", [None, True])
@pytest.mark.parametrize("root_tracked", [False, True])
@pytest.mark.parametrize("from_child", [False, True])
def test_a_fork_is_tracked_only_from_a_tracked_root(
    conversation_store: SqlAlchemyConversationStore,
    forked_by_owner: bool | None,
    root_tracked: bool,
    from_child: bool,
) -> None:
    """A fork's history is its source tree's; it never gets a stamp of its own."""
    from omnigent.chrome_browser_desktop_binding import PROVENANCE_TRACKED_LABEL_KEY

    root = conversation_store.create_conversation(
        labels={PROVENANCE_TRACKED_LABEL_KEY: "1"} if root_tracked else None
    )
    source = (
        conversation_store.create_conversation(parent_conversation_id=root.id)
        if from_child
        else root
    )

    fork = conversation_store.fork_conversation(
        source.id, created_by="alice", forked_by_owner=forked_by_owner
    )

    # Off (None), a sub-agent's fork doesn't read its root and stays untracked.
    expected = root_tracked and (not from_child or forked_by_owner is not None)
    assert (PROVENANCE_TRACKED_LABEL_KEY in fork.labels) is expected


def test_fork_drops_the_automation_run_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork serves no automation run, so its journal entries are not the run's,
    and the automation doesn't share the sessions it launches."""
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_LAUNCH_LABEL_KEY,
        SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
        SCHEDULED_TASK_POLICIES_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )

    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id,
        {
            SCHEDULED_TASK_RUN_LABEL_KEY: "0123456789abcdef0123456789abcdef",
            SCHEDULED_TASK_ACTIVITY_LABEL_KEY: "older-run",
            SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "older-run",
            SCHEDULED_TASK_LAUNCH_LABEL_KEY: "st_1",
            SCHEDULED_TASK_POLICIES_LABEL_KEY: "st_1",
        },
    )
    conversation_store.update_scheduled_run_label(source.id, "1" * 32, action="begin")

    fork = conversation_store.fork_conversation(source.id)

    assert SCHEDULED_TASK_RUN_LABEL_KEY not in fork.labels
    assert SCHEDULED_TASK_ACTIVITY_LABEL_KEY not in fork.labels
    assert SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY not in fork.labels
    assert SCHEDULED_TASK_LAUNCH_LABEL_KEY not in fork.labels
    # Or launches from the fork would be given the automation's current policies.
    assert SCHEDULED_TASK_POLICIES_LABEL_KEY not in fork.labels
    assert not any(key.startswith(SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX) for key in fork.labels)


def test_worker_finds_its_creator_run_by_the_stored_creator_id(db_uri: str) -> None:
    """A store that names sessions by other ids still gives a worker its creator's run."""
    from omnigent.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    )

    class ExternalIdStore(SqlAlchemyConversationStore):
        def __init__(self, uri: str) -> None:
            super().__init__(uri)
            self.stored_ids: dict[str, str] = {}

        def _conversation_storage_id(self, conversation_id: str) -> str:
            return self.stored_ids.get(conversation_id, conversation_id)

    store = ExternalIdStore(db_uri)
    run_id = "0123456789abcdef0123456789abcdef"
    source = store.create_conversation(
        labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_1", SCHEDULED_TASK_RUN_LABEL_KEY: run_id}
    )
    store.stored_ids["1001"] = source.id

    worker = store.create_conversation(labels={CREATED_BY_SESSION_LABEL_KEY: "1001"})

    assert worker.labels[CREATED_BY_SESSION_LABEL_KEY] == "1001"
    assert worker.labels[SCHEDULED_TASK_ORIGIN_LABEL_KEY] == "st_1"
    assert worker.labels[SCHEDULED_TASK_RUN_LABEL_KEY] == run_id


def test_fork_drops_sandbox_repo_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork must not inherit the source sandbox's labels: the repository is
    what a sandbox RELAUNCH re-clones, so a clone that asked for an empty
    sandbox would get the source's repo re-cloned into it on the first
    relaunch; the host id routes requests to the source's host, while the fork
    launches its own. The fork's own launch re-stamps whatever it resolves."""
    from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY, REQUESTED_HOST_ID_LABEL_KEY

    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id,
        {
            MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo#main",
            REQUESTED_HOST_ID_LABEL_KEY: "0123456789abcdef0123456789abcdef",
            "kept": "yes",
        },
    )

    fork = conversation_store.fork_conversation(source.id)

    assert fork.labels["kept"] == "yes"
    assert MANAGED_REPO_LABEL_KEY not in fork.labels
    assert REQUESTED_HOST_ID_LABEL_KEY not in fork.labels


def test_fork_drops_the_automation_source_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting a session deletes the automation its label names, so a fork of an
    automation's copy must not name that automation too."""
    from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id, {SCHEDULED_TASK_SOURCE_LABEL_KEY: "st_1", "kept": "yes"}
    )

    fork = conversation_store.fork_conversation(source.id)

    assert fork.labels["kept"] == "yes"
    assert SCHEDULED_TASK_SOURCE_LABEL_KEY not in fork.labels


@pytest.mark.parametrize("closed_by", ["label", "legacy_title"])
def test_fork_of_a_closed_child_is_open(
    conversation_store: SqlAlchemyConversationStore,
    closed_by: str,
) -> None:
    """Forking a closed child (a stopped side chat, a closed sub-agent) is how
    the user continues it, so the fork must not inherit the seal."""
    from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title="researcher:auth"
    )
    if closed_by == "label":
        conversation_store.set_labels(child.id, {CLOSED_LABEL_KEY: "true", "kept": "yes"})
    else:
        conversation_store.set_labels(child.id, {"kept": "yes"})
        conversation_store.update_conversation(
            child.id, title=f"researcher:auth:closed:{child.id}"
        )

    fork = conversation_store.fork_conversation(child.id)

    assert fork.labels["kept"] == "yes"
    assert not is_session_closed(fork.labels, fork.title, conversation_id=fork.id)
    assert fork.title == "Fork of researcher:auth"
    saved = conversation_store.get_conversation(child.id)
    assert saved is not None and is_session_closed(
        saved.labels, saved.title, conversation_id=saved.id
    )


def test_fork_drops_per_repo_sandbox_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The per-repo family (``omnigent.sandbox.repo.<index>``) is dropped by
    prefix on a fork, for the same reason as the legacy single label: the fork's
    own launch re-stamps whatever it resolves, so inheriting the source's would
    re-clone them even into a fork that asked for an empty sandbox."""
    from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY

    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id,
        {
            f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
            f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
            "kept": "yes",
        },
    )

    fork = conversation_store.fork_conversation(source.id)

    assert fork.labels["kept"] == "yes"
    assert not any(k.startswith(f"{MANAGED_REPO_LABEL_KEY}.") for k in fork.labels)


def test_fork_drops_per_user_pin_and_mute_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork is a NEW conversation, so it must not inherit the source's pins or
    mutes: no user's per-user key rides along (those keys have a dynamic
    suffix, so a prefix drop is required). Nor a user's running ``/loop``, whose
    timer stays with the source, nor the mark that the source was superseded."""
    from omnigent.stores.conversation_store import (
        LOOP_TIMER_LABEL_KEY,
        LOOP_TIMER_SUPERSEDED_LABEL_KEY,
        muted_label_key,
        pinned_label_key,
    )

    source = conversation_store.create_conversation()
    conversation_store.set_labels(
        source.id,
        {
            pinned_label_key("alice"): "1721760000000",
            pinned_label_key("bob"): "1700000000000",
            muted_label_key("alice"): "1",
            LOOP_TIMER_LABEL_KEY: "st_loop",
            LOOP_TIMER_SUPERSEDED_LABEL_KEY: "1",
            "kept": "yes",
        },
    )

    fork = conversation_store.fork_conversation(source.id)

    assert fork.labels["kept"] == "yes"
    assert pinned_label_key("alice") not in fork.labels
    assert pinned_label_key("bob") not in fork.labels
    assert muted_label_key("alice") not in fork.labels
    assert LOOP_TIMER_LABEL_KEY not in fork.labels
    assert LOOP_TIMER_SUPERSEDED_LABEL_KEY not in fork.labels


def test_side_chats_page_by_parent_in_id_order(tmp_path: Path) -> None:
    """A parent's side chats, generic and Codex, page in id order and nothing else is listed."""
    # Split databases: the listing must read only the Omnigent side.
    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path}/omnigent.db", f"sqlite:///{tmp_path}/conversations.db"
    )
    parent = store.create_conversation()
    generic = [store.create_conversation(side_chat_parent_id=parent.id) for _ in range(2)]
    codex = store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, side_chat_parent_id=parent.id
    )
    store.create_conversation(side_chat_parent_id=store.create_conversation().id)
    store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    store.set_labels(codex.id, {"omnigent.closed": "true"})

    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        first = store.list_side_chat_ids(parent.id, limit=2)
        rest = store.list_side_chat_ids(parent.id, after=first[-1], limit=2)
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)

    side_chats = [*generic, codex]
    assert first + rest == sorted(side_chat.id for side_chat in side_chats)
    assert len(queries) == 2
    with store._engine.connect() as conn:
        for statement, parameters in queries:
            plan = str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all())
            assert "ix_conversation_metadata_side_chat_parent_id" in plan, plan
            assert "TEMP B-TREE" not in plan, plan


def test_fork_lists_a_side_chat_and_marks_what_it_copied(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A side chat records its parent and its copies carry its id prefix; a fork of it doesn't."""
    source = conversation_store.create_conversation()
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp_{index}",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
            for index in range(3)
        ],
    )

    side_chat = conversation_store.fork_conversation(source.id, side_chat_parent_id=source.id)

    stored = conversation_store.get_conversation(side_chat.id)
    assert stored is not None and stored.side_chat_parent_id == source.id
    copied = [item.id for item in conversation_store.list_items(side_chat.id).data]
    assert len(copied) == 3
    assert all(item_id.startswith(side_chat.id[:12]) for item_id in copied)
    ordinary = conversation_store.fork_conversation(side_chat.id)
    assert ordinary.side_chat_parent_id is None
    recopied = [item.id for item in conversation_store.list_items(ordinary.id).data]
    assert not any(item_id.startswith(ordinary.id[:12]) for item_id in recopied)


def test_create_and_get(conversation_store: SqlAlchemyConversationStore) -> None:
    conv = conversation_store.create_conversation()
    assert len(conv.id) == 32

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.id == conv.id


async def test_background_work_starts_as_a_named_task(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """By default a store starts background work as a plain task under the given name."""

    async def work() -> str:
        return "finished"

    task = conversation_store.create_background_task(work(), name="continue-conv_1")
    assert task.get_name() == "continue-conv_1"
    assert await task == "finished"


def test_create_persists_initial_labels_and_overrides(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Create returns the initial session state without a follow-up update."""
    created = conversation_store.create_conversation(
        labels={
            "omnigent.ui": "terminal",
            "custom": "value",
            "long": "x" * 257,
        },
        reasoning_effort="high",
        model_override="model-a",
        cost_control_mode_override="on",
        subagent_routing_override="off",
        harness_override="codex-native",
    )

    assert created.labels == {
        "omnigent.ui": "terminal",
        "custom": "value",
        "long": "x" * 256,
    }
    assert created.reasoning_effort == "high"
    assert created.model_override == "model-a"
    assert created.cost_control_mode_override == "on"
    assert created.subagent_routing_override == "off"
    assert created.harness_override == "codex-native"

    fetched = conversation_store.get_conversation(created.id)
    assert fetched is not None
    assert fetched.labels == created.labels
    assert fetched.reasoning_effort == "high"
    assert fetched.model_override == "model-a"
    assert fetched.cost_control_mode_override == "on"
    assert fetched.subagent_routing_override == "off"
    assert fetched.harness_override == "codex-native"


def test_bounded_fetch_labels_pages_keyset_and_chunks_keys(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Bounded _fetch_labels pages by primary key, skips receipt buckets, and chunks IN keys."""
    from omnigent.db.db_models import SqlConversationLabel, workspace_scope
    from omnigent.server.feature_flags import Feature
    from omnigent.session_recovery import RECOVERY_LABEL_PREFIX
    from omnigent.stores.conversation_store.sqlalchemy_store import _fetch_labels
    from omnigent.stores.factory_delivery import RECEIPT_LABEL_PREFIX

    conv = conversation_store.create_conversation()
    bystander = conversation_store.create_conversation()
    conversation_store.set_labels(bystander.id, {"a_other": "1", "z_other": "2"})
    with workspace_scope(7):
        other_ws = conversation_store.create_conversation()
        conversation_store.set_labels(other_ws.id, {"a_ws": "1"})

    # Seed labels on both sides of RECEIPT_LABEL_PREFIX: 520 in the lower range (500 + 20)
    # and 500 ordinary + 1 hidden recovery key = 501 in the upper range (500 + 1), plus a
    # receipt key that must be skipped. A second conversation holds exactly 500 upper-range
    # keys with no hidden rows to exercise the exact 500 + 0 page-boundary termination.
    exact_500_conv = conversation_store.create_conversation()
    low_keys = [f"a_{idx:04d}" for idx in range(520)]
    high_keys = [f"z_{idx:04d}" for idx in range(500)]
    rows = [
        SqlConversationLabel(
            workspace_id=0,
            conversation_id=conv.id,
            key=k,
            value=f"v_{k}",
            updated_at=1_700_000_000,
        )
        for k in (*low_keys, *high_keys)
    ]
    rows.extend(
        SqlConversationLabel(
            workspace_id=0,
            conversation_id=exact_500_conv.id,
            key=k,
            value=f"e_{k}",
            updated_at=1_700_000_000,
        )
        for k in high_keys
    )
    rows.append(
        SqlConversationLabel(
            workspace_id=0,
            conversation_id=conv.id,
            key=f"{RECEIPT_LABEL_PREFIX}001",
            value="receipt_payload",
            updated_at=1_700_000_000,
        )
    )
    rows.append(
        SqlConversationLabel(
            workspace_id=0,
            conversation_id=conv.id,
            key=f"{RECOVERY_LABEL_PREFIX}phase",
            value="hidden",
            updated_at=1_700_000_000,
        )
    )
    with Session(conversation_store._conv_engine) as session, session.begin():
        session.add_all(rows)

    expected_all = {k: f"v_{k}" for k in (*low_keys, *high_keys)}
    requested_keys = tuple(low_keys[:210] + high_keys[:240] + ["missing_key", low_keys[0]])

    with serving_features(set()) as active:
        with recorded_statements(engines=[conversation_store._conv_engine]) as off_all_stmts:
            off_conv = conversation_store.get_conversation(conv.id)
            assert off_conv is not None
            off_all = off_conv.labels
        with recorded_statements(engines=[conversation_store._conv_engine]) as off_keys_stmts:
            off_keys = conversation_store.get_labels(conv.id, requested_keys)
        assert off_all == expected_all

        active.add(Feature.BOUNDED_STORE_READS)
        with recorded_statements(engines=[conversation_store._conv_engine]) as on_all_stmts:
            on_conv = conversation_store.get_conversation(conv.id)
            assert on_conv is not None
            on_all = on_conv.labels
        with recorded_statements(engines=[conversation_store._conv_engine]) as on_keys_stmts:
            on_keys = conversation_store.get_labels(conv.id, requested_keys)
        with recorded_statements(engines=[conversation_store._conv_engine]) as on_exact_stmts:
            exact_conv = conversation_store.get_conversation(exact_500_conv.id)
            assert exact_conv is not None
            assert exact_conv.labels == {k: f"e_{k}" for k in high_keys}
        with recorded_statements(engines=[conversation_store._conv_engine]) as on_empty_stmts:
            assert conversation_store.get_labels(conv.id, ()) == {}

        assert on_all == off_all == expected_all
        assert on_keys == off_keys

        # Also verify for_update=True works for both full reads and chunked key lookups.
        with conversation_store._conv_session("test_for_update") as sess:
            assert _fetch_labels(sess, conv.id, for_update=True) == expected_all
            assert _fetch_labels(sess, conv.id, keys=requested_keys, for_update=True) == off_keys

    off_label_stmts = [s for s in off_all_stmts if "FROM conversation_labels" in s]
    assert len(off_label_stmts) == 1 and "LIMIT" not in off_label_stmts[0]
    assert len([s for s in off_keys_stmts if "FROM conversation_labels" in s]) == 1

    on_label_stmts = [s for s in on_all_stmts if "FROM conversation_labels" in s]
    # Lower range: 520 rows -> 2 pages (500 + 20); upper range: 501 rows (500 z_* + 1 recovery)
    # -> 2 pages (500 + 1).
    assert len(on_label_stmts) == 4
    assert all("ORDER BY conversation_labels" in s and "LIMIT" in s for s in on_label_stmts)
    assert not any(" OR " in s for s in on_label_stmts)

    # Exact-500 upper range with no hidden rows: lower range 0 (1 stmt) + upper 500 + 0 (2 stmts).
    on_exact_label_stmts = [s for s in on_exact_stmts if "FROM conversation_labels" in s]
    assert len(on_exact_label_stmts) == 3

    on_key_stmts = [s for s in on_keys_stmts if "FROM conversation_labels" in s]
    # 451 unique keys -> ceil(451 / 200) = 3 chunks.
    assert len(on_key_stmts) == 3
    if conversation_store._conv_engine.dialect.name == "mysql":
        assert all("FORCE INDEX (PRIMARY)" in s for s in on_label_stmts)
        assert all("FORCE INDEX (PRIMARY)" in s for s in on_key_stmts)
    assert [s for s in on_empty_stmts if "FROM conversation_labels" in s] == []


def test_create_with_existing_caller_supplied_id_raises(db_uri: str) -> None:
    """A stable caller id turns a retry from another store into a typed conflict."""
    from omnigent.stores.conversation_store import ConversationAlreadyExistsError

    conversation_id = "a" * 32
    first_store = SqlAlchemyConversationStore(db_uri)
    second_store = SqlAlchemyConversationStore(db_uri)
    created = first_store.create_conversation(conversation_id=conversation_id)

    assert created.id == conversation_id
    with pytest.raises(ConversationAlreadyExistsError):
        second_store.create_conversation(conversation_id=conversation_id)


def test_create_retries_metadata_phase_after_conversation_commit(tmp_path: Path) -> None:
    """A metadata 40001 replays only that phase after the AP row commits."""
    from omnigent.db.db_models import SqlConversation, SqlConversationMetadata

    conversation_id = "b" * 32
    metadata_uri = f"sqlite:///{tmp_path / 'metadata.db'}"
    conversation_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    store = SqlAlchemyConversationStore(metadata_uri, conversation_uri)
    retrying_metadata_maker = _RetryOnceMaker(store._session_immediate)
    store._session_immediate = retrying_metadata_maker

    created = store.create_conversation(
        conversation_id=conversation_id,
        title="retry metadata",
        terminal_launch_args=["--safe"],
    )

    assert retrying_metadata_maker.attempts == 2
    assert created.id == conversation_id
    assert created.terminal_launch_args == ["--safe"]
    with store._conv_session("test_select_conversation") as session:
        assert session.query(SqlConversation).filter_by(id=conversation_id).count() == 1
    with store._session("test_select_metadata") as session:
        assert session.query(SqlConversationMetadata).filter_by(id=conversation_id).count() == 1


def test_get_nonexistent(conversation_store: SqlAlchemyConversationStore) -> None:
    assert conversation_store.get_conversation("c55a64c3f6f954fe0fc8738ba3f45f26") is None


def test_rename_conversation_if_title_matches_is_atomic(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation(title="original request title")

    renamed = conversation_store.rename_conversation_if_title_matches(
        conv.id,
        "original request title",
        "Debug request timeout",
    )
    stale = conversation_store.rename_conversation_if_title_matches(
        conv.id,
        "original request title",
        "Overwrite manual title",
    )

    assert renamed is not None
    assert renamed.title == "Debug request timeout"
    assert stale is None
    assert conversation_store.get_conversation(conv.id).title == "Debug request timeout"  # type: ignore[union-attr]


def test_get_conversations_bulk(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``get_conversations`` returns one entry per resolvable id, omits
    unknown ids, and carries each row's batched labels — matching what
    a per-id ``get_conversation`` fan-out would produce, which is what
    the ``WS /v1/sessions/updates`` rescan relies on.
    """
    a = conversation_store.create_conversation(title="alpha")
    b = conversation_store.create_conversation(title="beta")
    # Label only one row to prove labels are joined per-id, not smeared
    # across the batch or dropped for the unlabeled row.
    conversation_store.set_labels(a.id, {"omnigent.ui": "terminal"})

    result = conversation_store.get_conversations([a.id, b.id, "5eca720dc2bc6cdc3a99028d7bd0f917"])

    # The unknown id is omitted rather than mapped to None — the caller
    # treats absence as "no longer resolves".
    assert set(result) == {a.id, b.id}
    # Titles prove the real rows came back, not placeholder shells.
    assert result[a.id].title == "alpha"
    assert result[b.id].title == "beta"
    # Labels are attached to the row they belong to and only that row.
    assert result[a.id].labels == {"omnigent.ui": "terminal"}
    assert result[b.id].labels == {}

    conversation_store.set_labels(
        a.id, {f"example.unrelated-{index}": "value" for index in range(20)}
    )
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT") and "conversation_labels" in statement:
            queries.append((statement, parameters))

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        projected = conversation_store.get_conversations([a.id, b.id], label_keys=("omnigent.ui",))
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)
    assert projected[a.id].labels == {"omnigent.ui": "terminal"}
    assert projected[b.id].labels == {}
    assert len(queries) == 1
    statement, parameters = queries[0]
    assert "conversation_labels.key IN" in statement.replace('"', "").replace("`", "")
    assert "omnigent.ui" in (parameters.values() if isinstance(parameters, dict) else parameters)
    if conversation_store._conv_engine.dialect.name == "sqlite":
        with conversation_store._conv_engine.connect() as connection:
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
        assert "workspace_id=? AND conversation_id=? AND key=?" in plan, plan
    # The expiry count stays out of ordinary bulk reads and appears only when a caller names it.
    record_expired_automatic(conversation_store, a.id, trigger=uuid.uuid4().hex, since=1)
    ordinary = conversation_store.get_conversations([a.id, b.id])
    explicit = conversation_store.get_conversations(
        [a.id, b.id], label_keys=(EXPIRED_AUTOMATIC_LABEL,)
    )
    assert EXPIRED_AUTOMATIC_LABEL not in ordinary[a.id].labels
    assert EXPIRED_AUTOMATIC_LABEL in explicit[a.id].labels
    assert EXPIRED_AUTOMATIC_LABEL not in explicit[b.id].labels


def test_bulk_label_read_selects_conversation_ids_without_a_row_processor() -> None:
    """The id is hex-encoded once per conversation, so no Python callback runs per label row."""
    from sqlalchemy.dialects import mysql

    from omnigent.stores.conversation_store.sqlalchemy_store import _SELECT_BULK_LABELS

    dialect = mysql.dialect()
    id_type = _SELECT_BULK_LABELS.selected_columns[0].type
    assert id_type.dialect_impl(dialect).result_processor(dialect, None) is None


def test_get_conversations_empty_input_skips_query(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Empty id list returns an empty map without a database round-trip."""
    assert conversation_store.get_conversations([]) == {}


def test_bounded_get_conversations_chunks_pk_lookups_pages_labels_and_isolates_transactions(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Bounded get_conversations chunks PK lookups at 200, pages labels at 500, and bounds txns."""
    from sqlalchemy import insert as sa_insert
    from sqlalchemy.exc import StatementError

    from omnigent.db import utils as db_utils
    from omnigent.db.db_models import (
        SqlConversation,
        SqlConversationLabel,
        SqlConversationMetadata,
        workspace_scope,
    )
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod
    from tests._helpers.statements import recorded_statements

    # Seed 450 conversations (3 chunks at real 200-ID bound: 200 + 200 + 50), 30 unknown IDs,
    # missing metadata on every 3rd row, another workspace's rows, and heavy label boundaries:
    # - known_ids[0]: 0 labels
    # - known_ids[1]: exact 500 low-range labels + 1 receipt + 1 recovery + EXPIRED_AUTOMATIC
    # - known_ids[2]: 1,100 labels across both ordinary ranges with accented/mixed-case keys
    #   straddling the 500-row MySQL utf8mb4_unicode_ci boundary ("café" vs "caff", "A" vs "b")
    # - known_ids[3..449]: 1-2 labels each
    known_ids = [f"{idx + 1:032x}" for idx in range(450)]
    unknown_ids = [f"{10_000 + idx:032x}" for idx in range(30)]
    conv_rows = [
        {
            "workspace_id": 0,
            "id": cid,
            "root_conversation_id": cid,
            "created_at": 1_000 + idx,
            "updated_at": 2_000 + idx,
            "title": f"conv-{idx:04d}",
            "next_position": idx % 5,
            "archived": idx % 7 == 0,
        }
        for idx, cid in enumerate(known_ids)
    ] + [
        {
            "workspace_id": 7,
            "id": cid,
            "root_conversation_id": cid,
            "created_at": 9_000,
            "updated_at": 9_000,
            "title": "other-ws",
            "next_position": 0,
            "archived": False,
        }
        for cid in known_ids[:5]
    ]
    meta_rows = [
        {
            "workspace_id": 0,
            "id": cid,
            "kind": 1,
            "runner_id": f"r-{idx % 4}" if idx % 2 == 0 else None,
            "task_summary": f"sum-{idx}" if idx % 5 == 0 else None,
        }
        for idx, cid in enumerate(known_ids)
        if idx % 3 != 0
    ]
    label_rows: list[dict[str, Any]] = []
    # Exact 500 low-range labels + receipt + recovery + expired automatic on known_ids[1].
    for j in range(500):
        label_rows.append(
            {
                "workspace_id": 0,
                "conversation_id": known_ids[1],
                "key": f"a_exact_{j:04d}",
                "value": f"ve-{j}",
                "updated_at": 1,
            }
        )
    label_rows.extend(
        [
            {
                "workspace_id": 0,
                "conversation_id": known_ids[1],
                "key": f"{store_mod.RECEIPT_LABEL_PREFIX}rcpt1",
                "value": "ignored-receipt",
                "updated_at": 1,
            },
            {
                "workspace_id": 0,
                "conversation_id": known_ids[1],
                "key": f"{store_mod.RECOVERY_LABEL_PREFIX}internal",
                "value": "ignored-recovery",
                "updated_at": 1,
            },
            {
                "workspace_id": 0,
                "conversation_id": known_ids[1],
                "key": EXPIRED_AUTOMATIC_LABEL,
                "value": "3",
                "updated_at": 1,
            },
        ]
    )
    # 1,100 labels on known_ids[2]: 550 low-range (including collation edge keys) + 550 high-range.
    edge_keys = ["a_edge_café", "a_edge_caff", "a_edge_A000", "a_edge_b000"]
    for k in edge_keys:
        label_rows.append(
            {
                "workspace_id": 0,
                "conversation_id": known_ids[2],
                "key": k,
                "value": f"val-{k}",
                "updated_at": 1,
            }
        )
    for j in range(546):
        label_rows.append(
            {
                "workspace_id": 0,
                "conversation_id": known_ids[2],
                "key": f"a_heavy_{j:04d}",
                "value": f"vl-{j}",
                "updated_at": 1,
            }
        )
    for j in range(550):
        label_rows.append(
            {
                "workspace_id": 0,
                "conversation_id": known_ids[2],
                "key": f"z_heavy_{j:04d}",
                "value": f"vh-{j}",
                "updated_at": 1,
            }
        )
    for idx, cid in enumerate(known_ids[3:], start=3):
        label_rows.append(
            {
                "workspace_id": 0,
                "conversation_id": cid,
                "key": "omnigent.ui",
                "value": "web" if idx % 2 == 0 else "terminal",
                "updated_at": 1,
            }
        )
        if idx % 2 == 0:
            label_rows.append(
                {
                    "workspace_id": 0,
                    "conversation_id": cid,
                    "key": f"extra_{idx:04d}",
                    "value": "x",
                    "updated_at": 1,
                }
            )
    with conversation_store._conv_engine.begin() as conn:
        for start in range(0, len(conv_rows), 500):
            conn.execute(sa_insert(SqlConversation), conv_rows[start : start + 500])
        for start in range(0, len(label_rows), 500):
            conn.execute(sa_insert(SqlConversationLabel), label_rows[start : start + 500])
    with conversation_store._engine.begin() as conn:
        for start in range(0, len(meta_rows), 500):
            conn.execute(sa_insert(SqlConversationMetadata), meta_rows[start : start + 500])

    engines = list(dict.fromkeys([conversation_store._engine, conversation_store._conv_engine]))
    conv_dialect = conversation_store._conv_engine.dialect.name
    meta_dialect = conversation_store._engine.dialect.name

    @contextmanager
    def _observe() -> Any:
        stmts: list[tuple[str, Any]] = []
        txns: list[str] = []

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            stmts.append((stmt, params))

        def _on_begin(_conn: Any) -> None:
            txns.append("begin")

        def _on_end(_conn: Any) -> None:
            txns.append("end")

        for eng in engines:
            event.listen(eng, "before_cursor_execute", _on_exec)
        event.listen(conversation_store._conv_engine, "begin", _on_begin)
        event.listen(conversation_store._conv_engine, "rollback", _on_end)
        event.listen(conversation_store._conv_engine, "commit", _on_end)
        try:
            yield stmts, txns
        finally:
            for eng in engines:
                event.remove(eng, "before_cursor_execute", _on_exec)
            event.remove(conversation_store._conv_engine, "begin", _on_begin)
            event.remove(conversation_store._conv_engine, "rollback", _on_end)
            event.remove(conversation_store._conv_engine, "commit", _on_end)

    # Shuffled input with 120 duplicates, equivalent dashed/conv_ aliases, 30 unknown IDs,
    # and whitespace-containing malformed UUIDs.
    alias_ids = [
        str(uuid.UUID(known_ids[1])),
        f"conv_{known_ids[2]}",
        " " * 32,
        " " * 30 + "ab",
    ]
    mixed_ids = known_ids + known_ids[:120] + unknown_ids + alias_ids
    keys_300 = tuple(f"a_exact_{j:04d}" for j in range(300))

    with serving_features(set()) as active:
        # Empty input issues zero SQL in both flag states.
        for flag_on in (False, True):
            active.add(Feature.BOUNDED_STORE_READS) if flag_on else active.discard(
                Feature.BOUNDED_STORE_READS
            )
            with _observe() as (empty_stmts, _):
                assert conversation_store.get_conversations([]) == {}
            assert empty_stmts == []

        # Whole-operation flag-off statement budget via recorded_statements (3 queries, no hints).
        active.discard(Feature.BOUNDED_STORE_READS)
        with recorded_statements(db_uri) as off_all, _observe() as (off_stmts, _):
            off_full = conversation_store.get_conversations(mixed_ids)
        off_queries = [s for s in off_all if not s.lstrip().upper().startswith("PRAGMA")]
        assert len(off_queries) == 3
        assert all("FORCE INDEX" not in s for s, _ in off_stmts)

        # Flag ON parity across all 4 label_keys modes (None, (), few+expired, 300 exact keys).
        active.add(Feature.BOUNDED_STORE_READS)
        with shared_read_scope():
            assert conversation_store.get_conversation(known_ids[0]) is not None
            with _observe() as (on_stmts, on_txns):
                on_full = conversation_store.get_conversations(mixed_ids)
            assert conversation_store.get_conversation(known_ids[0]) is not None
        assert on_full == off_full
        assert len(on_full) == 450
        assert len(on_full[known_ids[1]].labels) == 500
        assert len(on_full[known_ids[2]].labels) == 1_100
        assert all(k in on_full[known_ids[2]].labels for k in edge_keys)
        assert EXPIRED_AUTOMATIC_LABEL not in on_full[known_ids[1]].labels
        assert on_txns[0] == "end" and on_txns.count("begin") >= 10

        conv_reads = [
            (s, p)
            for s, p in on_stmts
            if "FROM conversations" in s and "conversations.id IN (" in s
        ]
        meta_reads = [
            (s, p)
            for s, p in on_stmts
            if "FROM omnigent_conversation_metadata" in s
            and "omnigent_conversation_metadata.id IN (" in s
        ]
        label_reads = [(s, p) for s, p in on_stmts if "FROM conversation_labels" in s]
        # 450 known + 30 unknown + 2 whitespace-malformed = 482 unique query IDs -> 200+200+82.
        assert [len(p) - 1 for _, p in conv_reads] == [200, 200, 82]
        assert [len(p) - 1 for _, p in meta_reads] == [200, 200, 50]
        assert label_reads and any("UNION ALL" in s for s, _ in label_reads)
        for stmt, params in label_reads:
            assert "conversation_labels.conversation_id IN" not in stmt
            limits = _extract_sql_limits(stmt, params)
            assert limits and all(val == 500 for val in limits) and sum(limits) <= 10_000
            if conv_dialect == "mysql":
                assert "FORCE INDEX (PRIMARY)" in stmt
        if conv_dialect == "mysql":
            assert all("FORCE INDEX (PRIMARY)" in s for s, _ in conv_reads)
        if meta_dialect == "mysql":
            assert all("FORCE INDEX (PRIMARY)" in s for s, _ in meta_reads)

        # label_keys=() issues zero label queries; few + EXPIRED_AUTOMATIC and 300 keys match.
        for lkeys in ((), ("omnigent.ui", EXPIRED_AUTOMATIC_LABEL), keys_300):
            active.discard(Feature.BOUNDED_STORE_READS)
            off_k = conversation_store.get_conversations(known_ids[:15], label_keys=lkeys)
            active.add(Feature.BOUNDED_STORE_READS)
            with _observe() as (k_stmts, _):
                on_k = conversation_store.get_conversations(known_ids[:15], label_keys=lkeys)
            assert on_k == off_k
            k_lbl = [(s, p) for s, p in k_stmts if "FROM conversation_labels" in s]
            if lkeys == ():
                assert k_lbl == []
            else:
                assert k_lbl
                if conv_dialect == "mysql":
                    assert all("FORCE INDEX (PRIMARY)" in s for s, _ in k_lbl)
        assert (
            EXPIRED_AUTOMATIC_LABEL
            in conversation_store.get_conversations(
                [known_ids[1]], label_keys=(EXPIRED_AUTOMATIC_LABEL,)
            )[known_ids[1]].labels
        )

        # Unknown-only input issues zero label or metadata queries.
        with _observe() as (miss_stmts, _):
            assert conversation_store.get_conversations(unknown_ids) == {}
        assert not any("FROM conversation_labels" in s for s, _ in miss_stmts)
        assert not any("FROM omnigent_conversation_metadata" in s for s, _ in miss_stmts)

        # Genuinely invalid non-UUID raises StatementError identically flag OFF and ON.
        active.discard(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            conversation_store.get_conversations(["not-a-uuid"])
        active.add(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            conversation_store.get_conversations(["not-a-uuid"])

        # Workspace 7 isolation parity.
        with workspace_scope(7):
            active.add(Feature.BOUNDED_STORE_READS)
            ws7_res = conversation_store.get_conversations(known_ids[:10])
            assert set(ws7_res) == set(known_ids[:5])
            assert all(c.title == "other-ws" for c in ws7_res.values())

        # Exercise D1-sized reads against the same rows as the plain SQLite path.
        if conv_dialect == "sqlite":
            from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS

            projection_keys = tuple(f"projection_{index:02d}" for index in range(12))
            with conversation_store._conv_engine.begin() as conn:
                conn.execute(
                    sa_insert(SqlConversationLabel),
                    [
                        {
                            "workspace_id": 0,
                            "conversation_id": cid,
                            "key": key,
                            "value": f"{cid}:{key}",
                            "updated_at": 1,
                        }
                        for cid in known_ids[3:153]
                        for key in (*SESSION_SCOPE_LABEL_KEYS, *projection_keys)
                    ],
                )
            receipt_key = f"{store_mod.RECEIPT_LABEL_PREFIX}rcpt1"
            recovery_key = f"{store_mod.RECOVERY_LABEL_PREFIX}internal"
            cases = (
                (known_ids[:150], None),
                (known_ids[3:153], SESSION_SCOPE_LABEL_KEYS),
                (known_ids[3:123], projection_keys),
                (known_ids[:150], ()),
                ([known_ids[1]], (receipt_key, recovery_key, EXPIRED_AUTOMATIC_LABEL)),
                (known_ids[:15], keys_300),
            )
            for ids, label_keys in cases:
                requested = [*ids, *unknown_ids[:3], ids[0], ids[-1]]
                active.discard(Feature.BOUNDED_STORE_READS)
                expected = conversation_store.get_conversations(requested, label_keys=label_keys)
                active.add(Feature.BOUNDED_STORE_READS)
                with monkeypatch.context() as d1_mp, _observe() as (d1_stmts, _):
                    d1_mp.setattr(conversation_store._conv_engine.dialect, "name", "cloudflare_d1")
                    d1_mp.setattr(conversation_store._engine.dialect, "name", "cloudflare_d1")
                    actual = conversation_store.get_conversations(requested, label_keys=label_keys)
                assert actual == expected, label_keys
                assert set(actual) == set(ids)
                selects = [
                    (s, p)
                    for s, p in d1_stmts
                    if s.lstrip().upper().startswith(("SELECT", "(SELECT"))
                ]
                assert selects and all(len(p) <= 100 for _, p in selects), [
                    (s, len(p)) for s, p in selects if len(p) > 100
                ]
                if label_keys is None:
                    assert len(actual[known_ids[1]].labels) == 500
                    assert len(actual[known_ids[2]].labels) == 1_100
                    assert not {receipt_key, recovery_key, EXPIRED_AUTOMATIC_LABEL}.intersection(
                        actual[known_ids[1]].labels
                    )
                elif label_keys == ():
                    assert all(conv.labels == {} for conv in actual.values())
                    assert not any("FROM conversation_labels" in s for s, _ in selects)
                elif label_keys in (SESSION_SCOPE_LABEL_KEYS, projection_keys):
                    assert all(
                        conv.labels == {key: f"{cid}:{key}" for key in label_keys}
                        for cid, conv in actual.items()
                    )
                elif receipt_key in label_keys:
                    assert actual[known_ids[1]].labels == {EXPIRED_AUTOMATIC_LABEL: "3"}
                else:
                    assert len(actual[known_ids[1]].labels) == 300

        # Finite-pool regression: register a real 1-connection pool in _engine_cache so
        # SqlAlchemyConversationStore constructs through get_or_create_engine untouched.
        finite_uri = f"sqlite:///{tmp_path / 'finite_get_convs.db'}"
        finite_engine = create_small_pool_engine(finite_uri, pool_size=1, pool_timeout=1)
        prev_engine = db_utils._engine_cache.get(finite_uri)
        db_utils._engine_cache[finite_uri] = finite_engine
        try:
            finite_store = SqlAlchemyConversationStore(finite_uri)
            with finite_engine.begin() as conn:
                conn.execute(sa_insert(SqlConversation), conv_rows[:210])
                conn.execute(sa_insert(SqlConversationMetadata), meta_rows[:140])
                conn.execute(sa_insert(SqlConversationLabel), label_rows[:600])
            with shared_read_scope():
                assert finite_store.get_conversation(known_ids[0]) is not None
                f_res = finite_store.get_conversations(known_ids[:210])
                assert len(f_res) == 210 and len(f_res[known_ids[1]].labels) == 500
                assert finite_store.get_conversation(known_ids[0]) is not None
        finally:
            if prev_engine is None:
                db_utils._engine_cache.pop(finite_uri, None)
            else:
                db_utils._engine_cache[finite_uri] = prev_engine
            finite_engine.dispose()


def test_bounded_get_conversations_d1_dialect_compilation_stays_within_bind_limit() -> None:
    """Both upstream D1 and deployed SQLite-backed D1 shim stay <= 100 binds for 10-conv UNION."""
    from sqlalchemy.dialects.sqlite.base import SQLiteDialect
    from sqlalchemy.engine import Dialect

    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    dialects: list[Dialect] = [SQLiteDialect()]
    try:
        from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect
    except ImportError:
        pass  # Optional D1 dialect absent: still check the SQLite-family shim compilation.
    else:
        dialects.append(CloudflareD1Dialect())

    conv_ids = [f"{idx + 1:032x}" for idx in range(store_mod._RUNNER_SESSION_LABELS_UNION_CONVS)]
    for dialect in dialects:
        stmt = store_mod._build_bulk_label_union_stmt(
            0, conv_ids, store_mod._RUNNER_SESSION_LABELS_PAGE_SIZE, is_sqlite_family=True
        )
        compiled = stmt.compile(dialect=dialect)
        # Positional dialects bind every occurrence; unique names undercount repeated params.
        binds = len(compiled.positiontup) if compiled.positiontup else len(compiled.params)
        assert binds <= 100, (type(dialect).__name__, binds)


@pytest.mark.parametrize("cost", [None, 0.0, 1.234])
def test_get_session_activity(
    conversation_store: SqlAlchemyConversationStore,
    cost: float | None,
) -> None:
    """Each known id maps to its update time and live status; unknown ids are omitted."""
    a = conversation_store.create_conversation(title="alpha")
    b = conversation_store.create_conversation(title="beta")
    conversation_store.set_session_live_status(a.id, "waiting")
    conversation_store.set_runner_id(a.id, "runner_activity")
    conversation_store.set_pending_elicitation_count(a.id, 2)
    conversation_store.set_blocked_on(a.id, "permission prompt")
    conversation_store.touch_runner_liveness(["runner_activity"], 1_800_000_000)
    conversation_store.set_labels(
        a.id, {"omnigent.ui": "terminal", SCHEDULED_TASK_RUN_LABEL_KEY: "run_current"}
    )
    conversation_store.set_session_usage(a.id, {"total_cost_usd": cost})
    child = conversation_store.create_conversation(
        kind="sub_agent", title="child", parent_conversation_id=a.id
    )
    conversation_store.set_session_usage(child.id, {"total_cost_usd": 5.0})
    conversation_store.update_conversation(b.id, archived=True)

    statements: list[str] = []

    def record_query(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement.lower())

    event.listen(conversation_store._engine, "before_cursor_execute", record_query)
    try:
        result = conversation_store.get_session_activity(
            [a.id, b.id, child.id, a.id, "5eca720dc2bc6cdc3a99028d7bd0f917"]
        )
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", record_query)

    reads = [statement for statement in statements if statement.startswith("select")]
    # Only the current-run label is read, never the session's full label set.
    assert len(reads) == 3
    label_reads = [statement for statement in reads if "conversation_labels" in statement]
    assert len(label_reads) == 1
    assert re.search(r"\bkey\W* = ", label_reads[0])

    assert set(result) == {a.id, b.id, child.id}
    assert result[a.id].updated_at == conversation_store.get_conversation(a.id).updated_at  # type: ignore[union-attr]
    assert result[a.id].live_status == "waiting"
    assert result[a.id].runner_id == "runner_activity"
    assert result[a.id].pending_elicitation_count == 2
    assert result[a.id].blocked_on == "permission prompt"
    assert result[b.id].blocked_on is None
    assert result[a.id].runner_last_seen == 1_800_000_000
    assert result[b.id].runner_last_seen is None
    assert result[a.id].total_cost_usd == cost
    assert result[child.id].total_cost_usd == 5.0
    # A session that never reported a status has none recorded.
    assert result[b.id].live_status is None
    assert result[b.id].runner_id is None
    assert result[b.id].total_cost_usd is None
    assert result[a.id].archived is False
    assert result[b.id].archived is True
    assert result[a.id].current_run_id == "run_current"
    assert result[b.id].current_run_id is None
    assert conversation_store.get_session_activity([]) == {}


def test_list_latest_message_items_for_conversations(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``list_latest_message_items_for_conversations`` returns newest message
    rows per conversation in one batched call.

    The child-session summary route depends on this helper to avoid an
    event-loop-blocking N+1 ``list_items`` fan-out. This test seeds two
    conversations with interleaved item types, asks for two messages per
    conversation, and asserts exact per-conversation ordering and filtering.

    :param conversation_store: SQLAlchemy conversation store fixture.
    """
    conv_a = conversation_store.create_conversation(title="alpha")
    conv_b = conversation_store.create_conversation(title="beta")
    conv_empty = conversation_store.create_conversation(title="empty")

    conversation_store.append(
        conv_a.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_a",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "alpha old"}],
                    agent="worker",
                ),
            ),
            NewConversationItem(
                type="reasoning",
                response_id="resp_a",
                data=ReasoningData(
                    agent="worker",
                    summary=[{"type": "summary_text", "text": "thinking"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_a",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "alpha new"}],
                    agent="worker",
                ),
            ),
        ],
    )
    conversation_store.append(
        conv_b.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_b",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "bravo old"}],
                    agent="worker",
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_b",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "bravo middle"}],
                    agent="worker",
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_b",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "bravo new"}],
                    agent="worker",
                ),
            ),
        ],
    )

    result = conversation_store.list_latest_message_items_for_conversations(
        [conv_a.id, conv_b.id, conv_empty.id, "5eca720dc2bc6cdc3a99028d7bd0f917"],
        per_conversation_limit=2,
    )

    def _texts(conversation_id: str) -> list[str]:
        """Extract assistant text from the returned message items.

        :param conversation_id: Conversation id whose returned messages
            should be inspected.
        :returns: Ordered list of text blocks from that conversation's
            returned message items.
        """
        texts: list[str] = []
        for item in result[conversation_id]:
            assert isinstance(item.data, MessageData)
            texts.append(item.data.content[0]["text"])
        return texts

    assert set(result) == {conv_a.id, conv_b.id, conv_empty.id, "5eca720dc2bc6cdc3a99028d7bd0f917"}
    assert _texts(conv_a.id) == ["alpha new", "alpha old"]
    assert _texts(conv_b.id) == ["bravo new", "bravo middle"]
    assert result[conv_empty.id] == []
    assert result["5eca720dc2bc6cdc3a99028d7bd0f917"] == []


def test_latest_message_items_query_omits_search_text(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The ranked-message subquery must not select the heavy ``search_text``
    column — the preview caller never reads it, and pulling it roughly doubles
    the bytes transferred per row on a chatty child.

    Guards the projection so a future refactor can't silently go back to
    ``select(SqlConversationItem)`` (the whole row). Also seeds a message whose
    ``search_text`` differs from its visible text and asserts the returned item
    still carries the visible text, proving the preview reads ``data``.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        _latest_message_items_query,
    )

    query = _latest_message_items_query(["8af356d908005a65f872c246158c6293"], 1)
    columns = {c.key for c in query.selected_columns}
    assert "search_text" not in columns
    # The columns _to_item + the preview actually consume must all be present.
    assert {
        "conversation_id",
        "id",
        "response_id",
        "created_at",
        "status",
        "position",
        "type",
        "data",
        "created_by",
    } <= columns

    conv = conversation_store.create_conversation(title="chatty")
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_x",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "visible reply"}],
                    agent="worker",
                ),
            )
        ],
    )
    result = conversation_store.list_latest_message_items_for_conversations(
        [conv.id], per_conversation_limit=1
    )
    item = result[conv.id][0]
    assert isinstance(item.data, MessageData)
    assert item.data.content[0]["text"] == "visible reply"


def _message(text: str) -> NewConversationItem:
    """Build an assistant message item whose only text block is *text*."""
    return NewConversationItem(
        type="message",
        response_id="resp_latest",
        data=MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": text}],
            agent="worker",
        ),
    )


def _reasoning() -> NewConversationItem:
    """Build a non-message item that the latest-message query must skip."""
    return NewConversationItem(
        type="reasoning",
        response_id="resp_latest",
        data=ReasoningData(agent="worker", summary=[{"type": "summary_text", "text": "thinking"}]),
    )


@pytest.mark.parametrize("per_conversation_limit", [1, 3, 5, 50])
def test_list_latest_message_items_matches_per_conversation_list_items(
    conversation_store: SqlAlchemyConversationStore, per_conversation_limit: int
) -> None:
    """The batched read returns exactly what ``list_items(type="message",
    order="desc")`` returns per conversation: more, fewer and exactly the limit,
    interleaved non-message items, items sharing a ``created_at`` from one
    batch, an empty conversation, an unknown id and a duplicate id."""
    many = conversation_store.create_conversation(title="many")
    few = conversation_store.create_conversation(title="few")
    exact = conversation_store.create_conversation(title="exact")
    empty = conversation_store.create_conversation(title="empty")
    conversation_store.append(
        many.id, [_message(f"many {index}") for index in range(4)] + [_reasoning()]
    )
    conversation_store.append(many.id, [_reasoning(), _message("many 4"), _message("many 5")])
    conversation_store.append(few.id, [_reasoning(), _message("few 0")])
    conversation_store.append(
        exact.id, [_message(f"exact {index}") for index in range(per_conversation_limit)]
    )
    conversation_store.append(empty.id, [_reasoning()])
    unknown_id = "0d6f4f1fb1b84d4fa0d7a3c3e4b5a6c7"

    result = conversation_store.list_latest_message_items_for_conversations(
        [many.id, few.id, exact.id, empty.id, unknown_id, many.id],
        per_conversation_limit=per_conversation_limit,
    )

    assert list(result) == [many.id, few.id, exact.id, empty.id, unknown_id]
    for conversation_id in (many.id, few.id, exact.id, empty.id):
        expected = conversation_store.list_items(
            conversation_id, limit=per_conversation_limit, order="desc", type="message"
        ).data
        assert result[conversation_id] == expected
    assert result[unknown_id] == []


def test_latest_message_ranking_reads_only_the_covering_index(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Ranking messages per conversation must scan only the covering
    ``(workspace_id, conversation_id, type, position)`` index, and payloads must
    be read by exact key for the top-N rows alone, never by scanning every item
    of the conversations or the workspace."""
    engine = conversation_store._conv_engine
    if engine.dialect.name != "sqlite":
        pytest.skip("asserts the SQLite query plan")
    conversation = conversation_store.create_conversation(title="chatty")
    conversation_store.append(conversation.id, [_message(f"m {index}") for index in range(3)])
    executed: list[tuple[str, Any]] = []

    def _record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "row_number()" in statement:
            executed.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _record)
    try:
        conversation_store.list_latest_message_items_for_conversations([conversation.id], 2)
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    [(statement, parameters)] = executed
    with engine.connect() as connection:
        plan = [
            row[-1]
            for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
        ]

    assert any(
        "COVERING INDEX ix_conversation_items_conv_type_position" in step for step in plan
    ), plan
    payload_reads = [
        step for step in plan if "conversation_items" in step and "COVERING INDEX" not in step
    ]
    assert payload_reads == [
        "SEARCH conversation_items USING INDEX ix_conversation_items_conv_type_position "
        "(workspace_id=? AND conversation_id=? AND type=? AND position=?)"
    ], plan


def test_bounded_list_latest_message_items_uses_per_conversation_limit_and_matches_legacy(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded latest-message reads replace ROW_NUMBER() with per-conversation LIMIT reads."""
    from omnigent.db.db_models import workspace_scope
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    convs = [conversation_store.create_conversation(title=f"c{i}") for i in range(5)]
    # Seed varied counts: 15 messages interleaved with reasoning, 2 messages, 0 messages, etc.
    conversation_store.append(
        convs[0].id,
        [
            item
            for idx in range(15)
            for item in (_message(f"c0-{idx}"), *([_reasoning()] if idx % 3 == 0 else []))
        ],
    )
    conversation_store.append(convs[1].id, [_reasoning(), _message("c1-0"), _message("c1-1")])
    conversation_store.append(convs[2].id, [_reasoning(), _reasoning()])
    conversation_store.append(convs[3].id, [_message(f"c3-{idx}") for idx in range(6)])
    with workspace_scope(7):
        other_ws = conversation_store.create_conversation(title="other-ws")
        conversation_store.append(other_ws.id, [_message("ws7-msg")])

    from omnigent.db.utils import shared_read_scope

    assert store_mod._LATEST_MESSAGES_MAX_ROWS_PER_TRANSACTION <= 10_001

    unknown_id = uuid.uuid4().hex
    # Include both canonical-before-hyphenated and hyphenated-before-canonical UUID spellings
    # to prove equivalent DB identities are queried once and never duplicate messages.
    query_ids = [
        str(uuid.UUID(convs[1].id)).upper(),
        *[c.id for c in convs],
        unknown_id,
        convs[0].id,
        str(uuid.UUID(convs[0].id)),
        other_ws.id,
    ]

    monkeypatch.setattr(store_mod, "_LIST_ITEMS_MAX_ROWS_PER_STATEMENT", 4)
    monkeypatch.setattr(store_mod, "_LATEST_MESSAGES_MAX_ROWS_PER_TRANSACTION", 8)
    monkeypatch.setattr(store_mod, "_LATEST_MESSAGES_MAX_STATEMENTS_PER_TRANSACTION", 4)

    def _extract_limits(sql: str, params: Any) -> list[int]:
        if isinstance(params, dict):
            return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
        values: list[int] = []
        for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
            if match.group(1) is not None:
                values.append(int(match.group(1)))
            elif match.group(2) is not None:
                values.append(int(params[sql[: match.start()].count("?")]))
            else:
                values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
        return values

    @contextmanager
    def _capture_sql_and_txns() -> Iterator[tuple[list[tuple[str, Any]], list[int]]]:
        captured: list[tuple[str, Any]] = []
        # [begins, ends]
        txn_counts = [0, 0]

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            captured.append((stmt, params))

        def _on_begin(_conn: Any) -> None:
            txn_counts[0] += 1

        def _on_end(_conn: Any) -> None:
            txn_counts[1] += 1

        eng = conversation_store._conv_engine
        event.listen(eng, "before_cursor_execute", _on_exec)
        event.listen(eng, "begin", _on_begin)
        event.listen(eng, "rollback", _on_end)
        event.listen(eng, "commit", _on_end)
        try:
            yield captured, txn_counts
        finally:
            event.remove(eng, "before_cursor_execute", _on_exec)
            event.remove(eng, "begin", _on_begin)
            event.remove(eng, "rollback", _on_end)
            event.remove(eng, "commit", _on_end)

    with serving_features(set()) as active:
        for limit in (0, 1, 3, 4, 10, 20):
            active.discard(Feature.BOUNDED_STORE_READS)
            expected = conversation_store.list_latest_message_items_for_conversations(
                query_ids, per_conversation_limit=limit
            )
            active.add(Feature.BOUNDED_STORE_READS)
            actual = conversation_store.list_latest_message_items_for_conversations(
                query_ids, per_conversation_limit=limit
            )
            assert actual == expected, limit
            assert list(actual) == list(expected)
            assert len(actual[convs[0].id]) <= limit
            assert len(actual[convs[1].id]) <= limit

        active.discard(Feature.BOUNDED_STORE_READS)
        with _capture_sql_and_txns() as (off_stmts, _):
            conversation_store.list_latest_message_items_for_conversations(
                query_ids, per_conversation_limit=3
            )
        off_selects = [s for s, _ in off_stmts if "FROM conversation_items" in s]
        assert len(off_selects) == 1 and "row_number()" in off_selects[0].lower()

        active.add(Feature.BOUNDED_STORE_READS)
        # Run inside an active shared_read_scope() to prove page-level transaction rollover
        # starts and closes real DB transactions instead of sharing the ambient scope.
        with shared_read_scope():
            assert conversation_store.get_conversation(convs[0].id) is not None
            with _capture_sql_and_txns() as (on_stmts, multi_txns):
                multi_res = conversation_store.list_latest_message_items_for_conversations(
                    query_ids, per_conversation_limit=10
                )
            # Single conversation spanning multiple transactions (15 msgs -> 4+4 in txn 1,
            # then keyset-continued 4+3 in txn 2) must return all 15 newest-first messages.
            with _capture_sql_and_txns() as (single_stmts, single_txns):
                single_res = conversation_store.list_latest_message_items_for_conversations(
                    [convs[0].id], per_conversation_limit=15
                )

        assert len(multi_res[convs[0].id]) == 10
        assert len(single_res[convs[0].id]) == 15
        assert [item.data.content[0]["text"] for item in single_res[convs[0].id]] == [
            f"c0-{idx}" for idx in range(14, -1, -1)
        ]
        # 4 chunks (4+4 | 4+3) under 8-row transaction budget -> 2 isolated DB transactions.
        assert len([s for s, _ in single_stmts if "FROM conversation_items" in s]) == 4
        assert single_txns == [2, 2]

        selects = [(s, p) for s, p in on_stmts if "FROM conversation_items" in s]
        # 7 unique DB conversations (equivalent UUID spellings queried once):
        # c1(1) + c0(3: 4+4+2) + c2(1) + c3(2: 4+2) + c4(1) + unknown(1) + other_ws(1) = 10 reads.
        assert len(selects) == 10
        # Row budget 8 splits across 5 isolated DB transactions (mid-conversation on c0 and c3).
        assert multi_txns == [5, 5]
        assert not any("row_number()" in s.lower() for s, _ in selects)
        cursor_pages = [s for s, _ in selects if "<" in s]
        assert len(cursor_pages) == 3  # c0 pages 2 & 3 + c3 page 2
        for stmt, params in selects:
            assert "ORDER BY conversation_items.position DESC" in stmt
            assert "search_text" not in stmt.split("FROM", 1)[0]
            limits = _extract_limits(stmt, params)
            assert len(limits) == 1 and 1 <= limits[0] <= 4
            if conversation_store._conv_engine.dialect.name == "mysql":
                assert "FORCE INDEX (ix_conversation_items_conv_type_position)" in stmt


def test_update_title(conversation_store: SqlAlchemyConversationStore) -> None:
    conv = conversation_store.create_conversation()
    updated = conversation_store.update_conversation(conv.id, title="Chat 1")
    assert updated is not None
    assert updated.title == "Chat 1"

    assert (
        conversation_store.update_conversation("c55a64c3f6f954fe0fc8738ba3f45f26", title="x")
        is None
    )


def test_update_conversation_with_changes_reports_effort_changes(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()

    first = conversation_store.update_conversation_with_changes(conv.id, reasoning_effort="high")
    assert isinstance(first, ConversationUpdateResult)
    assert first.conversation.reasoning_effort == "high"
    assert first.reasoning_effort_changed is True
    assert first.model_override_changed is False

    no_op = conversation_store.update_conversation_with_changes(conv.id, reasoning_effort="high")
    assert no_op is not None
    assert no_op.reasoning_effort_changed is False
    assert no_op.model_override_changed is False

    changed = conversation_store.update_conversation_with_changes(conv.id, reasoning_effort="low")
    assert changed is not None
    assert changed.conversation.reasoning_effort == "low"
    assert changed.reasoning_effort_changed is True

    cleared = conversation_store.update_conversation_with_changes(
        conv.id, _unset_reasoning_effort=True
    )
    assert cleared is not None
    assert cleared.conversation.reasoning_effort is None
    assert cleared.reasoning_effort_changed is True

    clear_no_op = conversation_store.update_conversation_with_changes(
        conv.id, _unset_reasoning_effort=True
    )
    assert clear_no_op is not None
    assert clear_no_op.reasoning_effort_changed is False

    unrelated = conversation_store.update_conversation_with_changes(conv.id, title="Renamed")
    assert unrelated is not None
    assert unrelated.reasoning_effort_changed is False
    assert unrelated.model_override_changed is False


def test_update_conversation_with_changes_reports_model_changes(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()

    first = conversation_store.update_conversation_with_changes(conv.id, model_override="model-a")
    assert first is not None
    assert first.conversation.model_override == "model-a"
    assert first.reasoning_effort_changed is False
    assert first.model_override_changed is True

    no_op = conversation_store.update_conversation_with_changes(conv.id, model_override="model-a")
    assert no_op is not None
    assert no_op.model_override_changed is False

    changed = conversation_store.update_conversation_with_changes(
        conv.id, model_override="model-b"
    )
    assert changed is not None
    assert changed.conversation.model_override == "model-b"
    assert changed.model_override_changed is True

    cleared = conversation_store.update_conversation_with_changes(
        conv.id, _unset_model_override=True
    )
    assert cleared is not None
    assert cleared.conversation.model_override is None
    assert cleared.model_override_changed is True

    clear_no_op = conversation_store.update_conversation_with_changes(
        conv.id, _unset_model_override=True
    )
    assert clear_no_op is not None
    assert clear_no_op.model_override_changed is False


def test_update_conversation_with_changes_skips_write_for_identical_values(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Resending current values writes nothing; a real change still writes and stamps."""
    from omnigent.db.db_models import SqlConversation

    conv = conversation_store.create_conversation(labels={"existing": "kept"})
    settings: dict[str, Any] = {
        "title": "Chat",
        "reasoning_effort": "high",
        "model_override": "model-a",
        "cost_control_mode_override": "on",
        "subagent_routing_override": "off",
        "harness_override": "pi",
        "share_workspace_files": True,
    }
    assert conversation_store.update_conversation_with_changes(conv.id, **settings) is not None
    # Backdate the stamp so a redundant write would show up as an UPDATE.
    with conversation_store._conv_session("test_setup") as session:
        session.get(SqlConversation, (0, conv.id)).updated_at = 1
    before = conversation_store.get_conversation(conv.id)
    assert before is not None

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        identical = conversation_store.update_conversation_with_changes(conv.id, **settings)

    assert identical is not None
    assert [statement for statement in statements if is_write_statement(statement)] == []
    assert identical.conversation == before
    assert identical.reasoning_effort_changed is False
    assert identical.model_override_changed is False

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        renamed = conversation_store.update_conversation_with_changes(
            conv.id, **{**settings, "title": "Renamed"}
        )

    assert renamed is not None
    writes = [statement for statement in statements if is_write_statement(statement)]
    assert len(writes) == 1
    assert writes[0].startswith("UPDATE conversations SET ")
    assert "title=" in writes[0] and "updated_at=" in writes[0]
    assert renamed.conversation.title == "Renamed"
    assert renamed.conversation.updated_at > before.updated_at
    assert renamed.conversation.reasoning_effort == "high"
    assert renamed.conversation.labels == before.labels


def test_update_conversation_with_changes_missing_conversation(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    assert (
        conversation_store.update_conversation_with_changes(
            "c55a64c3f6f954fe0fc8738ba3f45f26",
            reasoning_effort="high",
            model_override="model-a",
        )
        is None
    )


def test_update_conversation_with_changes_retries_commit(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation(labels={"existing": "kept"})
    retrying_maker = _RetryOnceMaker(conversation_store._conv_session_immediate)
    conversation_store._conv_session_immediate = retrying_maker

    result = conversation_store.update_conversation_with_changes(
        conv.id,
        reasoning_effort="high",
        model_override="model-a",
        label_updates={"effort_reset": "false"},
    )

    assert retrying_maker.attempts == 2
    assert result is not None
    assert result.reasoning_effort_changed is True
    assert result.model_override_changed is True
    assert result.conversation.reasoning_effort == "high"
    assert result.conversation.model_override == "model-a"
    assert result.conversation.labels == {"existing": "kept", "effort_reset": "false"}

    committed = conversation_store.get_conversation(conv.id)
    assert committed is not None
    assert committed.reasoning_effort == "high"
    assert committed.model_override == "model-a"
    assert committed.labels == result.conversation.labels


def test_reported_model_round_trips_beside_the_request(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``reported_model`` (the harness's verbatim report) persists in the
    override blob independently of ``model_override`` (the user's
    request): writing one never disturbs the other, and both read back
    byte-for-byte.
    """
    conv = conversation_store.create_conversation()
    reported = conversation_store.update_conversation(
        conv.id, reported_model="claude-opus-4-8[1m]"
    )
    assert reported is not None
    assert reported.reported_model == "claude-opus-4-8[1m]"
    assert reported.model_override is None

    requested = conversation_store.update_conversation(conv.id, model_override="sonnet")
    assert requested is not None
    assert requested.model_override == "sonnet"
    assert requested.reported_model == "claude-opus-4-8[1m]"

    # Clearing the request leaves the report untouched.
    cleared = conversation_store.update_conversation(conv.id, _unset_model_override=True)
    assert cleared is not None
    assert cleared.model_override is None
    assert cleared.reported_model == "claude-opus-4-8[1m]"

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.reported_model == "claude-opus-4-8[1m]"


def test_update_archived_round_trip(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``update_conversation(archived=...)`` persists the flag both ways
    and a fresh conversation defaults to not-archived.

    Re-fetching via ``get_conversation`` (a separate read from the DB)
    proves the column was actually written, not just reflected on the
    in-session ORM object. A failure here means the archive column
    isn't persisted — the sidebar's archive button would appear to do
    nothing after a refresh.
    """
    conv = conversation_store.create_conversation()
    # Default state: a brand-new session is not archived. Read it back
    # from the DB so we exercise the server_default / column mapping.
    assert conversation_store.get_conversation(conv.id).archived is False

    archived = conversation_store.update_conversation(conv.id, archived=True)
    assert archived is not None
    assert archived.archived is True
    # Persisted, not just on the returned object.
    assert conversation_store.get_conversation(conv.id).archived is True

    unarchived = conversation_store.update_conversation(conv.id, archived=False)
    assert unarchived is not None
    assert unarchived.archived is False
    assert conversation_store.get_conversation(conv.id).archived is False


def test_update_archived_none_leaves_unchanged(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``archived=None`` (the default) must not touch the stored flag.

    The PATCH route passes ``archived=body.archived`` on every session
    update — including title-only edits where ``archived`` is ``None``.
    If ``None`` were treated as "set to false", renaming an archived
    session would silently unarchive it. This guards that.
    """
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(conv.id, archived=True)

    # A title-only update (archived defaults to None) must leave the
    # archived flag set.
    conversation_store.update_conversation(conv.id, title="Renamed")
    refetched = conversation_store.get_conversation(conv.id)
    assert refetched.title == "Renamed"
    assert refetched.archived is True, (
        "archived=None must leave the flag unchanged; a title-only edit "
        "unarchived the session, which would lose archive state on rename."
    )


def test_update_archived_bumps_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Toggling archived advances ``updated_at`` (like title/effort do).

    The clock is monkeypatched to a fixed, larger value so the bump is
    deterministic regardless of wall-clock resolution. The web client
    relies on this bump being acknowledged (``markConversationSeen``)
    so a self-initiated archive isn't mistaken for new activity — if
    the bump regressed to a no-op, that contract would silently change.
    """
    conv = conversation_store.create_conversation()
    created_at = conversation_store.get_conversation(conv.id).updated_at

    # Pin the clock past created_at so the new updated_at is unambiguous.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: created_at + 100,
    )
    updated = conversation_store.update_conversation(conv.id, archived=True)
    assert updated is not None
    assert updated.updated_at == created_at + 100, (
        f"archiving should stamp updated_at via now_epoch(); expected "
        f"{created_at + 100}, got {updated.updated_at}. If it equals "
        f"{created_at}, the archive write didn't mark the row changed."
    )


# ── Append & list items ──────────────────────────────


def test_append_and_list_items(conversation_store: SqlAlchemyConversationStore) -> None:
    conv = conversation_store.create_conversation()
    items = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Hello"}]),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "Hi there!"}],
                    agent="test-agent",
                ),
            ),
        ],
    )
    assert len(items) == 2
    assert len(items[0].id) == 32
    assert len(items[1].id) == 32

    page = conversation_store.list_items(conv.id)
    assert len(page.data) == 2
    assert page.data[0].data.role == "user"
    assert page.data[1].data.role == "assistant"


def _extract_sql_limits(sql: str, params: Any) -> list[int]:
    """Return every numeric LIMIT value bound in *sql* across pyformat, format, and qmark."""
    if isinstance(params, dict):
        return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
    values: list[int] = []
    for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
        if match.group(1) is not None:
            values.append(int(match.group(1)))
        elif match.group(2) is not None:
            values.append(int(params[sql[: match.start()].count("?")]))
        else:
            values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
    return values


@contextmanager
def _capture_sql_with_params(engine: Any) -> Iterator[list[tuple[str, Any]]]:
    """Capture ``(sql, params)`` tuples executed against *engine*."""
    captured: list[tuple[str, Any]] = []

    def _on_exec(_conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool) -> None:
        captured.append((stmt, params))

    event.listen(engine, "before_cursor_execute", _on_exec)
    try:
        yield captured
    finally:
        event.remove(engine, "before_cursor_execute", _on_exec)


def test_bounded_append_stable_id_probe_pages_multi_timestamp_ids(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded append probes newest-first via UNION ALL and bounds pending-replacement walks."""
    from omnigent.db.db_models import SqlConversationItem
    from omnigent.db.enum_codecs import encode_item_status, encode_item_type
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    assert store_mod._APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL <= 10_001

    conv = conversation_store.create_conversation()
    other = conversation_store.create_conversation()

    # Deterministic fixed UUIDs so sort order and batch splits never vary across runs.
    multi_id_a = "00000000000040008000000000000001"
    multi_id_b = "00000000000040008000000000000002"
    single_id = "00000000000040008000000000000003"
    unseen_id = "00000000000040008000000000000004"
    pending_collision_id = "00000000000040008000000000000005"

    def _encoded_text(label: str) -> Any:
        return conversation_store._encode_item_data(
            f'{{"role":"user","content":[{{"type":"input_text","text":"{label}"}}]}}'
        )

    # Seed multi_id_a in non-chronological insertion order with distinct payloads so the test
    # proves O(1) newest-first max(created_at) selection regardless of heap insertion order.
    rows: list[SqlConversationItem] = []
    pos = 0
    for ts in (5, 2, 0, 4, 1, 3):
        rows.append(
            SqlConversationItem(
                workspace_id=0,
                conversation_id=conv.id,
                id=multi_id_a,
                created_at=1_700_000_000 + ts,
                response_id=f"resp_a_{ts}",
                status=encode_item_status("completed"),
                position=pos,
                type=encode_item_type("message"),
                data=_encoded_text(f"saved_a_{ts}"),
                search_text="",
            )
        )
        pos += 1
    for ts in (2, 0, 1):
        rows.append(
            SqlConversationItem(
                workspace_id=0,
                conversation_id=conv.id,
                id=multi_id_b,
                created_at=1_700_000_100 + ts,
                response_id=f"resp_b_{ts}",
                status=encode_item_status("completed"),
                position=pos,
                type=encode_item_type("message"),
                data=_encoded_text(f"saved_b_{ts}"),
                search_text="",
            )
        )
        pos += 1
    rows.append(
        SqlConversationItem(
            workspace_id=0,
            conversation_id=conv.id,
            id=single_id,
            created_at=1_700_000_200,
            response_id="resp_3",
            status=encode_item_status("completed"),
            position=pos,
            type=encode_item_type("message"),
            data=_encoded_text("saved_single"),
            search_text="",
        )
    )
    pos += 1
    # Collision + pending-row exclusion: 6 newer pending_input timestamps over 1 older eligible
    # row (ts=1_700_000_400) plus an even older row (ts=1_700_000_399) to test descending walk
    # stopping at the first eligible row and candidate-budget exhaustion.
    for ts, resp, label in [
        (1_700_000_399, "resp_older", "older_eligible"),
        (1_700_000_400, "resp_eligible", "newest_eligible"),
        *((1_700_000_401 + idx, PENDING_INPUT_RESPONSE_ID, f"pending_{idx}") for idx in range(6)),
    ]:
        rows.append(
            SqlConversationItem(
                workspace_id=0,
                conversation_id=conv.id,
                id=pending_collision_id,
                created_at=ts,
                response_id=resp,
                status=encode_item_status("completed"),
                position=pos,
                type=encode_item_type("message"),
                data=_encoded_text(label),
                search_text="",
            )
        )
        pos += 1
    rows.append(
        SqlConversationItem(
            workspace_id=0,
            conversation_id=other.id,
            id=multi_id_a,
            created_at=1_700_000_900,
            response_id="resp_other",
            status=encode_item_status("completed"),
            position=0,
            type=encode_item_type("message"),
            data=_encoded_text("saved_other"),
            search_text="",
        )
    )
    with Session(conversation_store._conv_engine) as sess, sess.begin():
        sess.add_all(rows)
        sess.execute(
            text("UPDATE conversations SET next_position = :p WHERE id = :cid"),
            {"p": pos + 1, "cid": uuid.UUID(conv.id).bytes},
        )

    monkeypatch.setattr(store_mod, "_APPEND_STABLE_ID_PROBE_BATCH", 3)

    # Dashed/uppercase UUID inputs still match bare hex rows and return only newest row per ID.
    query_ids = [
        str(uuid.UUID(multi_id_a)).upper(),
        multi_id_b,
        single_id,
        unseen_id,
    ]
    with conversation_store._conv_session("test_probe") as sess:
        found_pairs = [
            (r.id, r.created_at)
            for r in store_mod._latest_eligible_stored_items_by_id(sess, conv.id, query_ids)
        ]
    assert found_pairs == [
        (multi_id_a, 1_700_000_005),
        (multi_id_b, 1_700_000_102),
        (single_id, 1_700_000_200),
    ]

    def _retry_items() -> list[NewConversationItem]:
        return [
            NewConversationItem(
                type="message",
                response_id="resp_retry",
                stable_id=sid,
                data=MessageData(role="user", content=[{"type": "input_text", "text": "retry"}]),
            )
            for sid in (multi_id_a, multi_id_b, single_id)
        ]

    dialect_name = conversation_store._conv_engine.dialect.name

    with serving_features(set()) as active:
        with _capture_sql_with_params(conversation_store._conv_engine) as off_stmts:
            off_res = conversation_store.append(conv.id, _retry_items())

        active.add(Feature.BOUNDED_STORE_READS)
        with _capture_sql_with_params(conversation_store._conv_engine) as on_stmts:
            on_res = conversation_store.append(conv.id, _retry_items())

        assert [r.id for r in on_res] == [r.id for r in off_res]
        assert all(r.deduplicated for r in on_res)
        # Newest-first probe deterministically selects max(created_at) in O(1) (no continuation).
        assert (on_res[0].created_at, on_res[0].response_id) == (1_700_000_005, "resp_a_5")
        assert on_res[0].data == MessageData(
            role="user", content=[{"type": "input_text", "text": "saved_a_5"}]
        )
        assert (on_res[1].created_at, on_res[1].response_id) == (1_700_000_102, "resp_b_2")
        assert on_res[1].data == MessageData(
            role="user", content=[{"type": "input_text", "text": "saved_b_2"}]
        )
        assert (on_res[2].created_at, on_res[2].response_id) == (1_700_000_200, "resp_3")

        # Collision + pending-row exclusion: skips 6 newer pending_input timestamps in bounded
        # descending chunks and selects the newest eligible row (ts=1_700_000_400), stopping
        # before reading older history.
        replace_item = NewConversationItem(
            type="message",
            response_id="resp_replace",
            stable_id=pending_collision_id,
            replaces_pending_id=pending_collision_id,
            data=MessageData(role="user", content=[{"type": "input_text", "text": "replace"}]),
        )
        with _capture_sql_with_params(conversation_store._conv_engine) as repl_stmts:
            repl_res = conversation_store.append(conv.id, [replace_item])
        assert len(repl_res) == 1 and repl_res[0].deduplicated is True
        assert (repl_res[0].created_at, repl_res[0].response_id) == (
            1_700_000_400,
            "resp_eligible",
        )
        assert repl_res[0].data == MessageData(
            role="user", content=[{"type": "input_text", "text": "newest_eligible"}]
        )
        repl_probes = [(s, p) for s, p in repl_stmts if "FROM conversation_items" in s]
        # 1 LIMIT 1 probe (ts=406 pending) + 2 LIMIT 3 tails (405..403, 402..400).
        assert len(repl_probes) == 3
        assert _extract_sql_limits(*repl_probes[0]) == [1]
        assert all(_extract_sql_limits(s, p) == [3] for s, p in repl_probes[1:])
        assert all("ORDER BY conversation_items.created_at DESC" in s for s, _ in repl_probes)
        if dialect_name == "mysql":
            assert all("FORCE INDEX (PRIMARY)" in s for s, _ in repl_probes)

        # Exhausting the aggregate candidate budget fails explicitly with CONFLICT rather than
        # silently truncating and inserting a duplicate row.
        monkeypatch.setattr(store_mod, "_APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL", 5)
        with _capture_sql_with_params(conversation_store._conv_engine) as budget_stmts:
            with pytest.raises(OmnigentError) as exc_info:
                conversation_store.append(conv.id, [replace_item])
        assert exc_info.value.code == ErrorCode.CONFLICT
        budget_probes = [(s, p) for s, p in budget_stmts if "FROM conversation_items" in s]
        budget_limits = [lim for s, p in budget_probes for lim in _extract_sql_limits(s, p)]
        # Probe (1) + tail 1 (3) + tail 2 clamped to remaining budget (1) = 5 <= 5.
        assert sum(budget_limits) <= 5
        monkeypatch.setattr(store_mod, "_APPEND_STABLE_ID_MAX_CANDIDATES_PER_CALL", 10_000)

        # Appending a fresh stable_id alongside existing ones inserts only the new item.
        fresh_res = conversation_store.append(
            conv.id,
            [
                *_retry_items()[:1],
                NewConversationItem(
                    type="message",
                    response_id="resp_new",
                    stable_id=unseen_id,
                    data=MessageData(role="user", content=[{"type": "input_text", "text": "new"}]),
                ),
            ],
        )
        assert [r.deduplicated for r in fresh_res] == [True, False]
        assert fresh_res[1].id == unseen_id

    off_probes = [s for s, _ in off_stmts if "FROM conversation_items" in s]
    assert len(off_probes) == 1 and "LIMIT" not in off_probes[0]

    # Ordinary multi-timestamp collisions resolve in a single subquery-wrapped UNION ALL
    # statement with LIMIT 1 per branch across every engine (including SQLite & Cloudflare D1).
    on_probes = [(s, p) for s, p in on_stmts if "FROM conversation_items" in s]
    assert len(on_probes) == 1
    assert "UNION ALL" in on_probes[0][0]
    assert _extract_sql_limits(*on_probes[0]) == [1, 1, 1]
    assert "conversation_items.id IN" not in on_probes[0][0]
    assert "ORDER BY conversation_items.created_at DESC" in on_probes[0][0]
    if dialect_name == "mysql":
        assert "FORCE INDEX (PRIMARY)" in on_probes[0][0]

    # Verify Cloudflare D1 (SQLite compiler subclass reporting dialect name "cloudflare_d1")
    # stays within its 100-bind ceiling and executes without SQLite parenthesized-UNION errors.
    monkeypatch.undo()
    assert store_mod._append_stable_id_batch_size("cloudflare_d1", True) == 20
    assert store_mod._append_stable_id_batch_size("sqlite", True) == 199
    assert store_mod._append_stable_id_batch_size("mysql", False) == 200
    if dialect_name == "sqlite":
        d1_ids = [f"000000000000400080000000000001{idx:02x}" for idx in range(25)]
        monkeypatch.setattr(conversation_store._conv_engine.dialect, "name", "cloudflare_d1")
        with _capture_sql_with_params(conversation_store._conv_engine) as d1_stmts:
            with conversation_store._conv_session("test_d1_probe") as sess:
                assert store_mod._latest_eligible_stored_items_by_id(sess, conv.id, d1_ids) == []
        d1_probes = [(s, p) for s, p in d1_stmts if "FROM conversation_items" in s]
        # 25 IDs split into 20 + 5 batches, each strictly <= 100 bound parameters on D1.
        assert len(d1_probes) == 2
        assert all(len(p) <= store_mod._D1_MAX_BOUND_PARAMETERS for _, p in d1_probes)


@pytest.mark.parametrize("scheduled_run", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_agent_output_append_reads_conversation_and_run_labels_with_the_lock(
    conversation_store: SqlAlchemyConversationStore, scheduled_run: bool, interrupted: bool
) -> None:
    """Agent output reads the row and run labels with the lock, still latches activity,
    and ends a run interruption."""
    from omnigent.stores.conversation_store import (
        RUN_INTERRUPTED_AT_LABEL_KEY,
        SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    )

    conversation = conversation_store.create_conversation()
    if scheduled_run:
        conversation_store.set_labels(
            conversation.id, {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run_1"}
        )
    if interrupted:
        conversation_store.set_labels(
            conversation.id, {RUN_INTERRUPTED_AT_LABEL_KEY: "1700000000"}
        )
    reply = NewConversationItem(
        type="message",
        response_id="resp_1",
        data=MessageData(
            role="assistant", agent="agent", content=[{"type": "output_text", "text": "done"}]
        ),
    )

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        conversation_store.append(conversation.id, [reply])

    reads = [
        statement for statement in statements if statement.lstrip().upper().startswith("SELECT")
    ]
    # Only the locking read loads the row; it also carries the run labels.
    row_reads = [read for read in reads if re.search(r"\bFROM conversations\b", read)]
    assert len(row_reads) == 1, reads
    assert "conversation_labels" in row_reads[0]
    # The only multi-key label read left is the latest-activity-error fold's.
    label_set_reads = [read for read in reads if re.search(r"key\W*\s+IN\s*\(", read)]
    assert len(label_set_reads) == 1, reads
    labels = conversation_store.get_conversation(conversation.id).labels
    assert labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) == ("run_1" if scheduled_run else None)
    assert labels.get(RUN_INTERRUPTED_AT_LABEL_KEY) == ("" if interrupted else None)


def test_agent_output_append_keeps_a_newer_run_interruption(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Output ends only the interruption it read, not one committed after that read."""
    from sqlalchemy import update

    from omnigent.db.db_models import SqlConversationLabel
    from omnigent.stores.conversation_store import RUN_INTERRUPTED_AT_LABEL_KEY

    conversation = conversation_store.create_conversation()
    conversation_store.set_labels(conversation.id, {RUN_INTERRUPTED_AT_LABEL_KEY: "1700000000"})
    real_load = conversation_store._lock_and_load_conversation

    def load_then_interrupt_again(*args: Any, **kwargs: Any) -> Any:
        loaded = real_load(*args, **kwargs)
        # Stands in for a disconnect committing a newer marker after the append's read.
        args[0].execute(
            update(SqlConversationLabel)
            .where(
                SqlConversationLabel.conversation_id == conversation.id,
                SqlConversationLabel.key == RUN_INTERRUPTED_AT_LABEL_KEY,
            )
            .values(value="1700000900")
        )
        return loaded

    monkeypatch.setattr(
        conversation_store, "_lock_and_load_conversation", load_then_interrupt_again
    )
    reply = NewConversationItem(
        type="message",
        response_id="resp_1",
        data=MessageData(
            role="assistant", agent="agent", content=[{"type": "output_text", "text": "done"}]
        ),
    )

    conversation_store.append(conversation.id, [reply])

    labels = conversation_store.get_conversation(conversation.id).labels
    assert labels[RUN_INTERRUPTED_AT_LABEL_KEY] == "1700000900"


def test_user_message_append_keeps_run_interruption(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Only agent output shows an interrupted run continued; a queued user message doesn't."""
    from omnigent.stores.conversation_store import RUN_INTERRUPTED_AT_LABEL_KEY

    conversation = conversation_store.create_conversation()
    conversation_store.set_labels(conversation.id, {RUN_INTERRUPTED_AT_LABEL_KEY: "1700000000"})
    message = NewConversationItem(
        type="message",
        response_id="resp_1",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hello"}]),
    )

    conversation_store.append(conversation.id, [message])

    labels = conversation_store.get_conversation(conversation.id).labels
    assert labels[RUN_INTERRUPTED_AT_LABEL_KEY] == "1700000000"


def test_append_records_human_author_attribution(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A human-authored item round-trips its author identity.

    Analogue of the comment ``created_by`` contract: the actor who
    posted the message is recorded on the persisted item and read back
    on listing.
    """
    conv = conversation_store.create_conversation()
    [persisted] = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_attr",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Please review"}],
                ),
                created_by="alice@example.com",
            )
        ],
    )

    assert persisted.created_by == "alice@example.com"
    [read_back] = conversation_store.list_items(conv.id).data
    assert read_back.created_by == "alice@example.com"


def test_append_leaves_created_by_none_for_agent_items(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Items appended without an actor (agent/tool/system) read back None.

    Keeps agent output distinguishable from human-authored messages.
    """
    conv = conversation_store.create_conversation()
    [persisted] = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_agent",
                data=MessageData(
                    role="assistant",
                    agent="my-agent",
                    content=[{"type": "output_text", "text": "Done"}],
                ),
            )
        ],
    )

    assert persisted.created_by is None
    [read_back] = conversation_store.list_items(conv.id).data
    assert read_back.created_by is None


def test_append_encodes_item_data_in_one_batch_call(db_uri: str) -> None:
    """append() routes every item's payload through _encode_item_data_batch
    exactly once, passing all payloads in item order — so a subclass whose
    encode is a per-call RPC can collapse the page into a single call.

    Guards the managed store's per-import CMK cost: one encrypt call per append,
    not one per item.
    """

    class RecordingStore(SqlAlchemyConversationStore):
        def __init__(self, uri: str) -> None:
            super().__init__(uri)
            self.batch_calls: list[list[str]] = []

        def _encode_item_data_batch(self, data_jsons: list[str]) -> list[str]:
            # Record the page, then defer to the identity default so the data
            # still round-trips through the plaintext column.
            self.batch_calls.append(list(data_jsons))
            return super()._encode_item_data_batch(data_jsons)

    store = RecordingStore(db_uri)
    conv = store.create_conversation()
    texts = [f"item-{i}" for i in range(5)]
    persisted = store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_batch",
                data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
            )
            for text in texts
        ],
    )

    # Exactly one batched encode call carrying all five payloads, in order.
    assert len(store.batch_calls) == 1
    encoded_page = store.batch_calls[0]
    assert len(encoded_page) == 5
    assert [json.loads(payload)["content"][0]["text"] for payload in encoded_page] == texts

    # Data round-trips: persisted order and read-back both match the input.
    assert [item.data.content[0]["text"] for item in persisted] == texts
    read_back = store.list_items(conv.id).data
    assert [item.data.content[0]["text"] for item in read_back] == texts


@pytest.mark.parametrize("recovering", [False, True])
def test_append_retry_reuses_prepared_id_and_encoded_payload(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    recovering: bool,
) -> None:
    """A serialization replay repeats SQL, not ID generation or encoding."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from sqlalchemy.exc import DBAPIError

    from omnigent.session_recovery import RECOVERY_PROMPT, SessionRecovery

    class SerializationFailure(Exception):
        sqlstate = "40001"

    class RecordingStore(SqlAlchemyConversationStore):
        def __init__(self, uri: str) -> None:
            super().__init__(uri)
            self.encode_calls = 0

        def _encode_item_data_batch(self, data_jsons: list[str]) -> list[str]:
            self.encode_calls += 1
            return super()._encode_item_data_batch(data_jsons)

    class RetryOnceMaker:
        def __init__(self, delegate: Any) -> None:
            self.engine = MagicMock()
            self.engine.dialect.name = "cockroachdb"
            self.query_name_prefix = delegate.query_name_prefix
            self._delegate = delegate
            self.attempts = 0

        @contextmanager
        def __call__(self, query_name: str) -> Iterator[Session]:
            with self._delegate(query_name) as session:
                yield session
                self.attempts += 1
                if self.attempts == 1:
                    raise DBAPIError("commit", {}, SerializationFailure(), False)

    item_id = "1" * 32
    id_calls = 0

    def generate_id(_item_type: str) -> str:
        nonlocal id_calls
        id_calls += 1
        return item_id

    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.generate_item_id",
        generate_id,
    )
    store = RecordingStore(db_uri)
    conv = store.create_conversation()
    recovery = SessionRecovery(
        "a" * 32, "runner", 100, phase="dispatching", attempts=1, attempt_id="attempt"
    )
    if recovering:
        assert store.replace_session_recovery(conv.id, None, recovery)
    retrying_maker = RetryOnceMaker(store._conv_session_immediate)
    store._conv_session_immediate = retrying_maker
    statements: list[str] = []

    def capture_statement(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement.strip().upper())

    event.listen(store._conv_engine, "before_cursor_execute", capture_statement)
    try:
        [persisted] = store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="resp_retry",
                    data=MessageData(
                        role="user",
                        content=[
                            {
                                "type": "input_text",
                                "text": RECOVERY_PROMPT if recovering else "retry once",
                            }
                        ],
                    ),
                )
            ],
        )
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", capture_statement)

    assert retrying_maker.attempts == 2
    if store._conv_engine.dialect.name == "sqlite":
        assert statements.count("BEGIN IMMEDIATE") == 2
    else:
        assert sum(statement.endswith("FOR UPDATE") for statement in statements) == 2
    assert id_calls == 1
    assert store.encode_calls == 1
    assert persisted.id == item_id
    assert persisted.data.is_meta is recovering
    assert store.get_session_recovery(conv.id) == (recovery if recovering else None)
    assert [item.id for item in store.list_items(conv.id).data] == [item_id]


def test_append_function_call_items(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    items = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_002",
                data=FunctionCallData(
                    agent="test-agent",
                    name="get_weather",
                    arguments='{"city": "SF"}',
                    call_id="call_001",
                ),
            ),
            NewConversationItem(
                type="function_call_output",
                response_id="resp_002",
                data=FunctionCallOutputData(
                    call_id="call_001",
                    output='{"temp": 65}',
                ),
            ),
        ],
    )
    assert len(items[0].id) == 32
    assert len(items[1].id) == 32


def test_append_tool_output_with_nul_bytes(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """
    Tool output containing NUL (0x00) bytes must still persist.

    Reproduces the production failure where a tool returned bytes from
    a binary file: the embedded NUL hit a Postgres text column and
    aborted the whole INSERT (``psycopg.DataError: PostgreSQL text
    fields cannot contain NUL (0x00) bytes``), so the function call
    output never persisted. SQLite tolerates NUL, so the deterministic
    guard below is reading the persisted columns and asserting no raw
    NUL survived — that fails if the store stops stripping NUL.
    """
    conv = conversation_store.create_conversation()
    # "marker_unique_token" is space-delimited from the NUL run so we
    # can later prove it remained FTS-indexable after sanitization.
    nul_output = "binary chunk \x00\x00\x00\x00 marker_unique_token"
    items = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="function_call_output",
                response_id="resp_nul",
                data=FunctionCallOutputData(
                    call_id="call_nul",
                    output=nul_output,
                ),
            ),
        ],
    )
    # append() returning normally (not raising DataError) is the
    # primary reproduction: pre-fix this INSERT aborted on Postgres.
    item_id = items[0].id
    assert len(item_id) == 32

    # The payload round-trips faithfully: NUL is preserved in the data
    # column (json.dumps escapes it to the literal 6-char
    # backslash-u0000 sequence, which Postgres accepts and json.loads
    # decodes back). Stripping is lossy for the FTS index only, never
    # for the stored output.
    page = conversation_store.list_items(conv.id)
    assert page.data[0].data.output == nul_output

    # Deterministic backend-agnostic guard: inspect the persisted
    # columns directly. search_text must have had its raw NUL removed
    # (this is the line that fails if append() stops calling
    # strip_nul_bytes); data must carry no raw NUL either (json
    # escaping keeps it as the literal backslash-u0000 sequence).
    engine = get_or_create_engine(db_uri)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT data, search_text FROM conversation_items WHERE id = :id"),
            {"id": bytes.fromhex(item_id)},  # id column is now 16-byte binary
        ).one()
    assert "\x00" not in row.search_text
    assert "\x00" not in row.data

    # The meaningful, NUL-adjacent token is still searchable, proving
    # sanitization dropped only the NUL and left real tokens indexed.
    _grant_search_access(db_uri, conv.id)
    results = conversation_store.search(
        "marker_unique_token", conversation_id=conv.id, accessible_by=_SEARCHER
    )
    assert [r.id for r in results] == [item_id]


def test_append_reasoning_item(conversation_store: SqlAlchemyConversationStore) -> None:
    conv = conversation_store.create_conversation()
    items = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="reasoning",
                response_id="resp_003",
                data=ReasoningData(
                    agent="test-agent",
                    summary=[{"type": "summary_text", "text": "Thinking..."}],
                ),
            ),
        ],
    )
    assert len(items[0].id) == 32


def test_append_error_item_round_trips_for_history(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Persisted ``error`` items survive the real SQLAlchemy store path
    and flatten to the same shape ``GET /sessions/{id}/items`` returns.

    A regression here reproduces the web symptom where a live
    ``response.error`` banner appears but disappears after refresh:
    either append/list rejects the new item type, or the API shape no
    longer contains the fields ``itemsToBlocks`` needs to rebuild the
    banner.

    :param conversation_store: SQLAlchemy conversation store fixture.
    """
    conv = conversation_store.create_conversation()
    [persisted] = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="error",
                response_id="resp_failed",
                data=ErrorData(
                    source="execution",
                    code="native_terminal_start_failed",
                    message="Native Codex requires the 'codex' CLI on PATH.",
                ),
            ),
        ],
    )

    assert len(persisted.id) == 32
    [read_back] = conversation_store.list_items(conv.id).data
    assert read_back.id == persisted.id
    assert read_back.response_id == "resp_failed"
    assert isinstance(read_back.data, ErrorData)
    assert read_back.data.message == "Native Codex requires the 'codex' CLI on PATH."
    assert read_back.to_api_dict() == {
        "id": persisted.id,
        "response_id": "resp_failed",
        "type": "error",
        "status": "completed",
        "created_at": read_back.created_at,
        "source": "execution",
        "code": "native_terminal_start_failed",
        "message": "Native Codex requires the 'codex' CLI on PATH.",
    }


# ── Ordering & cursors ───────────────────────────────


def test_position_ordering(conversation_store: SqlAlchemyConversationStore) -> None:
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_a",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "First"}]),
            ),
        ],
    )
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_b",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Second"}]),
            ),
        ],
    )
    page = conversation_store.list_items(conv.id)
    assert len(page.data) == 2
    texts = [page.data[i].data.content[0]["text"] for i in range(2)]
    assert texts == ["First", "Second"]


def test_position_not_enforced_by_db(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The position index is plain (non-unique): the DB permits duplicate positions.

    Strict position uniqueness is owned by the ``next_position`` allocator under
    ``_lock_conversation`` (proven by
    ``test_concurrent_appends_do_not_collide_on_position``), not the index — no
    code catches a position IntegrityError. This documents that raw
    duplicate-position inserts are accepted at the DB level.
    """
    from omnigent.db.db_models import SqlConversationItem
    from omnigent.db.enum_codecs import encode_item_status, encode_item_type
    from omnigent.db.utils import generate_item_id

    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_dup",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "first"}],
                ),
            ),
        ],
    )
    existing_created_at = conversation_store.list_items(conv.id).data[0].created_at

    def _duplicate_position_row(created_at: int) -> SqlConversationItem:
        return SqlConversationItem(
            id=generate_item_id("message"),
            conversation_id=conv.id,
            response_id="resp_dup",
            created_at=created_at,
            status=encode_item_status("completed"),
            position=0,  # duplicate
            type=encode_item_type("message"),
            data='{"role":"user","content":[]}',
            search_text="",
        )

    # Neither a same-second nor a later-second duplicate is rejected now: the
    # index is not UNIQUE, and distinct ids keep the PK unique so both persist.
    with conversation_store._session("test_setup") as session:
        session.add(_duplicate_position_row(existing_created_at))
    with conversation_store._session("test_setup") as session:
        session.add(_duplicate_position_row(existing_created_at + 1))


def test_concurrent_appends_do_not_collide_on_position(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Two concurrent ``append()`` calls on the same conversation
    must not collide on position assignment.

    Reproduces the UNIQUE-constraint race observed 2026-04-30 in
    a live REPL session with the user's 20-shell scenario: the
    agent loop's incremental tool-call persist and the steering
    inbox's auto-injection of idle-notification user messages
    both ran ``append()`` for the same conversation_id. Both
    transactions read ``max(position) = N``, both INSERTed at
    position ``N+1``, the loser crashed with
    ``IntegrityError: UNIQUE constraint failed:
    conversation_items.conversation_id, conversation_items.position``.

    The race window came from SQLite starting transactions as
    DEFERRED (no write lock until first DML), so the
    ``select(max(position))`` in :meth:`append` ran without
    holding any lock. Fixed by upgrading
    :meth:`_lock_conversation` from a no-op on SQLite to an
    UPDATE that escalates the transaction to RESERVED.

    What this test proves and what a failure means:

    - Running N appends concurrently on the same conversation
      produces N items with N distinct positions, no
      ``IntegrityError``. If a thread raises, the
      transaction-escalation fix regressed.
    - Final positions are contiguous from 0 to ``items_per_thread *
      threads - 1``. Gaps would mean a write succeeded but its
      position was reused — a worse failure mode than the
      IntegrityError.

    Does NOT use mocks: real :class:`SqlAlchemyConversationStore`,
    real SQLite (the conftest's per-test temp DB), real threads
    so SQLite's actual lock semantics participate.
    """
    import threading

    conv = conversation_store.create_conversation()
    threads_count = 8
    items_per_thread = 5
    errors: list[Exception] = []
    errors_lock = threading.Lock()

    def _append_n(thread_idx: int) -> None:
        try:
            for i in range(items_per_thread):
                conversation_store.append(
                    conv.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id=f"resp_t{thread_idx}",
                            data=MessageData(
                                role="user",
                                content=[
                                    {
                                        "type": "input_text",
                                        "text": f"t{thread_idx}-{i}",
                                    }
                                ],
                            ),
                        ),
                    ],
                )
        except Exception as exc:
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_append_n, args=(i,)) for i in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    # No thread raised — the lock escalation prevented every
    # IntegrityError. If non-empty, the race regressed and the
    # user-reported "UNIQUE constraint failed" symptom is back.
    assert errors == [], (
        f"Concurrent appends raised {len(errors)} error(s); the "
        f"first was: {errors[0]!r}. The position-race fix in "
        f"_lock_conversation regressed — SQLite transactions are "
        f"running concurrent SELECT max(position) without a "
        f"write lock again."
    )

    # All items persisted with distinct IDs. Position
    # uniqueness is enforced by the
    # ``ix_conversation_items_conversation_id_position`` UNIQUE
    # index on the SQL table, so any race that produced
    # duplicate positions would have raised IntegrityError —
    # caught above. The remaining check here is that no append
    # silently dropped: every (thread, item) pair surfaced as
    # exactly one ConversationItem in the public listing.
    items = conversation_store.list_items(conv.id, limit=1000).data
    expected_count = threads_count * items_per_thread
    assert len(items) == expected_count, (
        f"expected {expected_count} items; got {len(items)}. "
        f"Some appends silently dropped despite not raising — "
        f"that would be a worse regression than the original "
        f"IntegrityError."
    )
    item_ids = {item.id for item in items}
    assert len(item_ids) == expected_count, (
        f"expected {expected_count} distinct item IDs; got "
        f"{len(item_ids)}. Duplicate IDs would mean an item was "
        f"persisted twice or list_items returned duplicates."
    )

    # Positions are contiguous 0..N-1. The UNIQUE index catches *reused*
    # positions (IntegrityError, asserted above), but a counter that
    # over-advances — or an append silently skipped — leaves a *gap* with no
    # error. list_items hides position, so assert on the raw column directly.
    assert _stored_positions(conversation_store, conv.id) == list(range(expected_count)), (
        "concurrent appends must allocate a gap-free 0..N-1 position sequence"
    )


def test_heavy_batch_racing_steering_append_does_not_collide(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Models the exact user-reported race shape from 2026-04-30:
    one path appends a heavy batch (assistant message +
    function_call + function_call_output items, mirroring the
    workflow's incremental tool-call persist via
    ``_handle_executor_event``), while a second path concurrently
    appends a single user message (mirroring the steering
    inbox's auto-injection of an idle notification).

    The unit test ``test_concurrent_appends_do_not_collide_on_position``
    proves the SQL-level race exists with N homogeneous threads.
    This test pins the SHAPE of the user's actual failure: a
    multi-item append (which holds the reserve longer because it
    inserts more rows) racing a single-item append (the steering
    write). If a regression introduces a DIFFERENT race window
    that only surfaces under this asymmetric pattern, this test
    catches it.

    On revert: the heavy-batch thread holds RESERVED while
    inserting message + fc + fco, the steering thread blocks on
    busy_timeout, then re-reads max_pos. With the fix, no
    IntegrityError. Without the fix, the steering thread reads
    max_pos before the heavy batch commits and one of them
    crashes.
    """
    import threading

    conv = conversation_store.create_conversation()
    barrier = threading.Barrier(2, timeout=10.0)
    errors: list[tuple[str, Exception]] = []
    errors_lock = threading.Lock()

    def _heavy_batch() -> None:
        """Mimics ``_handle_executor_event``: 1 message + 1 fc + 1 fco per call."""
        try:
            barrier.wait()
            for i in range(20):
                conversation_store.append(
                    conv.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="resp_workflow",
                            data=MessageData(
                                role="assistant",
                                content=[
                                    {
                                        "type": "output_text",
                                        "text": f"calling tool {i}",
                                    }
                                ],
                                agent="agent_test",
                            ),
                        ),
                        NewConversationItem(
                            type="function_call",
                            response_id="resp_workflow",
                            data=FunctionCallData(
                                name="sys_terminal_launch",
                                arguments=f'{{"session": "sh{i}"}}',
                                call_id=f"call_{i}",
                                agent="agent_test",
                            ),
                        ),
                        NewConversationItem(
                            type="function_call_output",
                            response_id="resp_workflow",
                            data=FunctionCallOutputData(
                                call_id=f"call_{i}",
                                output='{"status": "launched"}',
                            ),
                        ),
                    ],
                )
        except Exception as exc:
            with errors_lock:
                errors.append(("heavy_batch", exc))

    def _steering_appends() -> None:
        """Mimics the steering inbox auto-injecting idle notifications."""
        try:
            barrier.wait()
            for i in range(20):
                conversation_store.append(
                    conv.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="resp_steering",
                            data=MessageData(
                                role="user",
                                content=[
                                    {
                                        "type": "input_text",
                                        "text": (f"[System: terminal sh{i} is idle]"),
                                    }
                                ],
                            ),
                        ),
                    ],
                )
        except Exception as exc:
            with errors_lock:
                errors.append(("steering", exc))

    heavy = threading.Thread(target=_heavy_batch)
    steering = threading.Thread(target=_steering_appends)
    heavy.start()
    steering.start()
    heavy.join(timeout=30.0)
    steering.join(timeout=30.0)

    # Neither thread crashed — the lock escalation serialized
    # both. Without the fix, one of them raises
    # ``IntegrityError: UNIQUE constraint failed:
    # conversation_items.conversation_id, conversation_items.position``.
    assert errors == [], (
        f"Heavy-batch + steering append race produced {len(errors)} "
        f"error(s). First: {errors[0]!r}. The user-reported "
        f"2026-04-30 IntegrityError is back."
    )

    # Total = 20 batches × 3 items + 20 steering items = 80.
    # Position uniqueness is enforced by the SQL UNIQUE index
    # on (conversation_id, position) — any race that produced a
    # duplicate would have raised above. So count + ID
    # distinctness is sufficient evidence that the lock
    # escalation worked.
    items = conversation_store.list_items(conv.id, limit=1000).data
    assert len(items) == 80, f"expected 80 items; got {len(items)}"
    item_ids = {item.id for item in items}
    assert len(item_ids) == 80, (
        f"expected 80 distinct item IDs; got {len(item_ids)}. "
        f"Duplicate IDs would mean an item was persisted twice."
    )

    # Gap-free 0..79 across both threads: the heavy batch advances the
    # next_position counter by 3 and the steering append by 1, so a counter
    # that mis-advances under this asymmetric race would skip or reuse a
    # position without tripping the UNIQUE index. Assert the raw column.
    assert _stored_positions(conversation_store, conv.id) == list(range(80)), (
        "heavy-batch + steering appends must allocate a gap-free 0..79 sequence"
    )


def _make_5_items(conversation_store: SqlAlchemyConversationStore, conv_id: str):
    """Helper: append 5 messages and return the persisted items."""
    return conversation_store.append(
        conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_x",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"msg-{i}"}],
                ),
            )
            for i in range(5)
        ],
    )


def test_list_items_after_cursor(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    items = _make_5_items(conversation_store, conv.id)

    page = conversation_store.list_items(conv.id, after=items[1].id, limit=2)
    assert len(page.data) == 2
    assert page.data[0].id == items[2].id


def test_list_items_desc_order(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    _make_5_items(conversation_store, conv.id)
    page_asc = conversation_store.list_items(conv.id, order="asc")
    page_desc = conversation_store.list_items(conv.id, order="desc")
    assert [it.id for it in page_asc.data] == list(reversed([it.id for it in page_desc.data]))


def test_list_items_desc_with_after_cursor(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """In desc order, 'after' means items with lower position."""
    conv = conversation_store.create_conversation()
    items = _make_5_items(conversation_store, conv.id)
    # desc full page: [4, 3, 2, 1, 0]
    page1 = conversation_store.list_items(conv.id, limit=2, order="desc")
    assert page1.data[0].id == items[4].id
    assert page1.data[1].id == items[3].id
    assert page1.has_more is True

    page2 = conversation_store.list_items(conv.id, limit=2, order="desc", after=page1.last_id)
    assert page2.data[0].id == items[2].id
    assert page2.data[1].id == items[1].id


def test_list_items_before_cursor(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    items = _make_5_items(conversation_store, conv.id)
    # asc order: [0, 1, 2, 3, 4]; before item[3] should give [0, 1, 2]
    page = conversation_store.list_items(conv.id, before=items[3].id, order="asc")
    assert [it.id for it in page.data] == [items[i].id for i in range(3)]
    assert conversation_store.list_items(conv.id, before_position=3).data == page.data
    assert (
        conversation_store.list_items(conv.id, before=items[3].id, before_position=2).data
        == items[:2]
    )
    assert conversation_store.list_items(conv.id, before_position=3, order="desc").data == list(
        reversed(page.data)
    )


def test_list_items_cursor_scoped_to_conversation(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A cursor id from another conversation never supplies a position.

    The cursor lookup is scoped to conversation_id so it stays a
    primary-key point lookup. A foreign cursor id therefore resolves to
    no row and raises: an unresolvable cursor must be distinguishable
    from a completed enumeration (an empty page would read as "no more
    items"), and must never silently use the other conversation's
    position as a cutoff.
    """
    from omnigent.db.db_models import workspace_scope

    conv = conversation_store.create_conversation()
    other = conversation_store.create_conversation()
    items = _make_5_items(conversation_store, conv.id)
    other_items = _make_5_items(conversation_store, other.id)

    with pytest.raises(StaleCursorError):
        conversation_store.list_items(conv.id, after=other_items[1].id)
    with pytest.raises(StaleCursorError):
        conversation_store.list_items(conv.id, before=other_items[1].id)
    with workspace_scope(17):
        assert conversation_store.list_items(conv.id).data == []
        with pytest.raises(StaleCursorError):
            conversation_store.list_items(conv.id, after=items[1].id)


def _captured_item_statements(
    store: SqlAlchemyConversationStore, run
) -> list[tuple[str, int | None]]:
    """
    Capture the compiled SQL and LIMIT value (``None`` when unlimited) of every
    ``conversation_items`` SELECT that ``run()`` sends to the database.

    Values are read from the statement objects at the engine boundary — the
    same place a backend sees them — so the assertion holds for exactly what
    each SQL statement asked for, not what the store returned.
    """
    captured: list[tuple[str, int | None]] = []

    def _before(conn, clauseelement, multiparams, params, execution_options):
        sql = str(
            clauseelement.compile(dialect=store._conv_engine.dialect)
            if hasattr(clauseelement, "compile")
            else clauseelement
        )
        if "FROM conversation_items" not in sql or not sql.lstrip().upper().startswith("SELECT"):
            return
        limit_clause = getattr(clauseelement, "_limit_clause", None)
        value = getattr(limit_clause, "value", None) if limit_clause is not None else None
        captured.append((sql, value if isinstance(value, int) else None))

    event.listen(store._conv_engine, "before_execute", _before)
    try:
        run()
    finally:
        event.remove(store._conv_engine, "before_execute", _before)
    return captured


def _captured_item_statement_limits(store: SqlAlchemyConversationStore, run) -> list[int]:
    """Capture the LIMIT value of every limited ``conversation_items`` SELECT."""
    return [lim for _, lim in _captured_item_statements(store, run) if lim is not None]


def _append_n_messages(conversation_store: SqlAlchemyConversationStore, conv_id: str, n: int):
    """Helper: append ``n`` small messages and return the persisted items."""
    return conversation_store.append(
        conv_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_bulk",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"bulk-{i}"}],
                ),
            )
            for i in range(n)
        ],
    )


# The deployed managed-Postgres backend served item reads fine at
# ``limit<=400`` and 500'd at ``limit>=500`` on a large conversation. Reads
# above this row count are therefore proven to be unservable there; no single
# SQL statement may ask for more.
_DEPLOYED_SAFE_READ_ROWS = 400


def test_list_items_large_page_reads_in_bounded_statements(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A large requested page must never become one oversized SQL read.

    A deployed managed-Postgres backend failed a single big-page read of a
    large conversation (500 at ``limit>=500``) while serving the same rows
    fine in smaller statements — which broke every ``limit=1000`` caller,
    most visibly claude-native cold resume. The page must be assembled from
    bounded per-statement reads, while the returned page stays identical:
    complete, ordered, and correctly flagged ``has_more``.
    """
    from omnigent.db.db_models import SqlConversationItem

    conv = conversation_store.create_conversation()
    items = _append_n_messages(conversation_store, conv.id, 550)

    pages = []
    materialized_item_ids: list[str] = []

    def record_item_load(row: SqlConversationItem, _context: object) -> None:
        materialized_item_ids.append(row.id)

    event.listen(SqlConversationItem, "load", record_item_load)
    try:
        limits = _captured_item_statement_limits(
            conversation_store,
            lambda: pages.append(conversation_store.list_items(conv.id, limit=500)),
        )
    finally:
        event.remove(SqlConversationItem, "load", record_item_load)
    [page] = pages

    assert materialized_item_ids == [], (
        f"Item pages must not allocate ORM instances; loaded {len(materialized_item_ids)}"
    )
    assert limits, "expected at least one conversation_items SELECT"
    oversized = [lim for lim in limits if lim > _DEPLOYED_SAFE_READ_ROWS]
    assert not oversized, (
        f"list_items sent statements asking for {oversized} rows — beyond the "
        f"{_DEPLOYED_SAFE_READ_ROWS}-row reads the deployed backend is proven "
        f"to serve; a big-conversation page must be stitched from bounded reads"
    )

    # The stitched page is byte-for-byte what one big read used to return.
    assert page.data == items[:500]
    assert page.has_more is True
    assert page.first_id == items[0].id
    assert page.last_id == items[499].id

    # And the follow-up cursor page picks up exactly where it left off.
    rest = conversation_store.list_items(conv.id, limit=500, after=page.last_id)
    assert [it.id for it in rest.data] == [it.id for it in items[500:]]
    assert rest.has_more is False


def test_list_items_large_page_desc_and_cursor_cross_chunks(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Chunked assembly preserves ordering/cursor semantics in ``desc`` order
    and with an ``after`` cursor that lands mid-conversation.
    """
    conv = conversation_store.create_conversation()
    items = _append_n_messages(conversation_store, conv.id, 450)

    desc_page = conversation_store.list_items(conv.id, limit=430, order="desc")
    assert [it.id for it in desc_page.data] == [it.id for it in reversed(items)][:430]
    assert desc_page.has_more is True

    after_page = conversation_store.list_items(conv.id, limit=430, after=items[9].id)
    assert [it.id for it in after_page.data] == [it.id for it in items[10:440]]
    assert after_page.has_more is True


def test_list_items_small_page_stays_single_statement(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Pages at or under the per-statement cap keep the single-SELECT shape —
    the chunking is strictly a big-page fallback, not a per-page overhead.
    """
    conv = conversation_store.create_conversation()
    _append_n_messages(conversation_store, conv.id, 12)

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        limits = _captured_item_statement_limits(
            conversation_store,
            lambda: conversation_store.list_items(conv.id, limit=10),
        )
    assert limits == [11], limits  # limit + 1 sentinel row, one statement
    [item_query] = [statement for statement in statements if statement.startswith("SELECT")]
    projection = item_query.split("FROM", 1)[0]
    assert "search_text" not in projection
    assert "workspace_id" not in projection
    assert "conversation_id" not in projection


def test_bounded_list_items_filters_pending_in_python_and_matches_legacy(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Bounded list_items skips pending rows in Python over <=200-row chunks and bounds cursors."""
    from omnigent.server.feature_flags import Feature

    conv = conversation_store.create_conversation()
    payload = conversation_store._encode_item_data(
        '{"role":"user","content":[{"type":"input_text","text":"m"}]}'
    )
    reasoning_payload = conversation_store._encode_item_data(
        json.dumps(ReasoningData(agent="test", summary=[]).model_dump(exclude_none=True))
    )
    msg_type = encode_item_type("message")
    rsn_type = encode_item_type("reasoning")
    status_done = encode_item_status("completed")
    status_prog = encode_item_status("in_progress")

    # Mix 240 ordinary items (messages + reasoning) with pending runs at head, middle (130 in a
    # row, exceeding MAX_PENDING_INPUTS), and tail.
    rows: list[SqlConversationItem] = []
    ordinary_ids: list[str] = []
    pending_ids: list[str] = []
    pos = 0

    def add_row(
        *,
        pending: bool,
        is_reasoning: bool = False,
        response_id_override: str | None = None,
    ) -> str:
        nonlocal pos
        item_id = uuid.uuid4().hex
        rows.append(
            SqlConversationItem(
                workspace_id=0,
                conversation_id=conv.id,
                id=item_id,
                created_at=1_700_000_000 + pos,
                response_id=(
                    response_id_override
                    if response_id_override is not None
                    else (PENDING_INPUT_RESPONSE_ID if pending else f"resp_{pos // 10}")
                ),
                status=status_prog if pending else status_done,
                position=pos,
                type=rsn_type if is_reasoning else msg_type,
                data=reasoning_payload if is_reasoning else payload,
                search_text="",
            )
        )
        pos += 1
        if response_id_override is None:
            (pending_ids if pending else ordinary_ids).append(item_id)
        return item_id

    for _ in range(15):
        add_row(pending=True)
    # Imported case-variant response_id: excluded by legacy SQL on case-insensitive MySQL,
    # kept on case-sensitive SQLite/PostgreSQL. Bounded reads must match the active dialect.
    case_variant_id = add_row(
        pending=False, response_id_override=PENDING_INPUT_RESPONSE_ID.upper()
    )
    for idx in range(120):
        add_row(pending=False, is_reasoning=(idx % 5 == 0))
    for _ in range(130):
        add_row(pending=True)
    for idx in range(120):
        add_row(pending=False, is_reasoning=(idx % 7 == 0))
    for _ in range(25):
        add_row(pending=True)

    with Session(conversation_store._conv_engine) as session, session.begin():
        session.add_all(rows)

    with serving_features(set()) as active:
        cases: list[dict[str, Any]] = [
            {"limit": 1, "order": "asc"},
            {"limit": 1, "order": "desc"},
            {"limit": 20, "order": "asc"},
            {"limit": 20, "order": "desc"},
            {"limit": 199, "order": "asc"},
            {"limit": 200, "order": "asc"},
            {"limit": 201, "order": "asc"},
            {"limit": 240, "order": "asc"},
            {"limit": 500, "order": "desc"},
            {"limit": 50, "order": "asc", "type": "message"},
            {"limit": 50, "order": "desc", "type": "reasoning"},
            {"limit": 60, "order": "asc", "after": ordinary_ids[100]},
            {"limit": 60, "order": "desc", "after": ordinary_ids[140]},
            {"limit": 40, "order": "asc", "after": pending_ids[50]},
            {"limit": 40, "order": "asc", "before": ordinary_ids[150]},
            {"limit": 40, "order": "asc", "after": ordinary_ids[10], "before": ordinary_ids[200]},
            {"limit": 40, "order": "asc", "before_position": 200},
        ]
        for kwargs in cases:
            active.discard(Feature.BOUNDED_STORE_READS)
            expected = conversation_store.list_items(conv.id, **kwargs)
            active.add(Feature.BOUNDED_STORE_READS)
            actual = conversation_store.list_items(conv.id, **kwargs)
            assert actual == expected, kwargs

        # Confirm case-variant parity exercised the active backend's collation.
        active.add(Feature.BOUNDED_STORE_READS)
        all_bounded_ids = {
            item.id for item in conversation_store.list_items(conv.id, limit=500).data
        }
        if conversation_store._conv_engine.dialect.name == "mysql":
            assert case_variant_id not in all_bounded_ids
        else:
            assert case_variant_id in all_bounded_ids

        with pytest.raises(StaleCursorError):
            conversation_store.list_items(conv.id, after=uuid.uuid4().hex)

        # Verify SQL shape with flag OFF vs ON (flag OFF keeps 2-query budget with unlimited
        # legacy cursor lookup; flag ON bounds every SELECT, data LIMIT <= 200, cursor LIMIT == 2,
        # != absent from WHERE, and MySQL FORCE INDEX hints).
        active.discard(Feature.BOUNDED_STORE_READS)
        off_captured = _captured_item_statements(
            conversation_store,
            lambda: conversation_store.list_items(conv.id, limit=25, after=ordinary_ids[5]),
        )
        assert len(off_captured) == 2
        off_cursors = [
            (s, lim) for s, lim in off_captured if "SELECT conversation_items.position" in s
        ]
        off_chunks = [
            (s, lim) for s, lim in off_captured if "ORDER BY conversation_items.position" in s
        ]
        assert len(off_cursors) == 1 and off_cursors[0][1] is None
        assert len(off_chunks) == 1 and off_chunks[0][1] == 26
        assert "response_id !=" in off_chunks[0][0].split("WHERE", 1)[1]
        assert not any("FORCE INDEX" in s for s, _ in off_captured)

        active.add(Feature.BOUNDED_STORE_READS)
        captured = _captured_item_statements(
            conversation_store,
            lambda: conversation_store.list_items(
                conv.id, limit=250, after=ordinary_ids[5], type="message"
            ),
        )

        assert captured and all(lim is not None for _, lim in captured), captured
        chunk_entries = [
            (s, lim) for s, lim in captured if "ORDER BY conversation_items.position" in s
        ]
        cursor_entries = [
            (s, lim) for s, lim in captured if "SELECT conversation_items.position" in s
        ]
        assert len(chunk_entries) + len(cursor_entries) == len(captured)
        assert chunk_entries
        assert all(lim is not None and lim <= 200 for _, lim in chunk_entries)
        assert all("response_id !=" not in s.split("WHERE", 1)[1] for s, _ in chunk_entries)
        assert len(cursor_entries) == 1 and cursor_entries[0][1] == 2
        if conversation_store._conv_engine.dialect.name == "mysql":
            assert all(
                "FORCE INDEX (ix_conversation_items_conv_type_position)" in s
                for s, _ in chunk_entries
            )
            assert "FORCE INDEX (PRIMARY)" in cursor_entries[0][0]
            with recorded_statements(engines=[conversation_store._conv_engine]) as untyped_stmts:
                conversation_store.list_items(conv.id, limit=10)
            untyped_chunks = [
                s for s in untyped_stmts if "ORDER BY conversation_items.position" in s
            ]
            assert untyped_chunks and all(
                "FORCE INDEX (ix_conversation_items_conversation_id_position)" in s
                for s in untyped_chunks
            )


def test_bounded_list_items_cursor_raises_on_duplicate_id_and_handles_pending_only(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LIMIT 2 preserves MultipleResultsFound, pending-only stays empty, refills cap raw rows."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    assert store_mod._LIST_ITEMS_MAX_RAW_ROWS_PER_CALL <= 10_001

    empty = conversation_store.create_conversation()
    pending_only = conversation_store.create_conversation()
    dup_conv = conversation_store.create_conversation()
    over_budget = conversation_store.create_conversation()
    payload = conversation_store._encode_item_data(
        '{"role":"user","content":[{"type":"input_text","text":"x"}]}'
    )
    dup_id = uuid.uuid4().hex
    # On MySQL's case-insensitive collation, uppercase PENDING_INPUT bypasses append's exact-match
    # cap yet is hidden by the DB visibility projection; seed > MAX_PENDING_INPUTS such rows
    # followed by visible rows to verify the aggregate raw-row refill budget fails explicitly.
    hidden_response_id = (
        PENDING_INPUT_RESPONSE_ID.upper()
        if conversation_store._conv_engine.dialect.name == "mysql"
        else PENDING_INPUT_RESPONSE_ID
    )
    with Session(conversation_store._conv_engine) as session, session.begin():
        session.add_all(
            [
                SqlConversationItem(
                    workspace_id=0,
                    conversation_id=pending_only.id,
                    id=uuid.uuid4().hex,
                    created_at=1_700_000_000 + idx,
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    status=encode_item_status("in_progress"),
                    position=idx,
                    type=encode_item_type("message"),
                    data=payload,
                    search_text="",
                )
                for idx in range(5)
            ]
            + [
                SqlConversationItem(
                    workspace_id=0,
                    conversation_id=dup_conv.id,
                    id=dup_id,
                    created_at=1_700_000_000 + idx,
                    response_id="resp_dup",
                    status=encode_item_status("completed"),
                    position=idx,
                    type=encode_item_type("message"),
                    data=payload,
                    search_text="",
                )
                for idx in range(2)
            ]
            + [
                SqlConversationItem(
                    workspace_id=0,
                    conversation_id=over_budget.id,
                    id=uuid.uuid4().hex,
                    created_at=1_700_000_000 + idx,
                    response_id=hidden_response_id if idx < 150 else "resp_visible",
                    status=encode_item_status("completed"),
                    position=idx,
                    type=encode_item_type("message"),
                    data=payload,
                    search_text="",
                )
                for idx in range(165)
            ]
        )

    with serving_features({Feature.BOUNDED_STORE_READS}):
        for cid in (empty.id, pending_only.id):
            page = conversation_store.list_items(cid, limit=10)
            assert page.data == [] and page.first_id is None and page.last_id is None
            assert page.has_more is False
        with pytest.raises(MultipleResultsFound):
            conversation_store.list_items(dup_conv.id, after=dup_id)

        monkeypatch.setattr(store_mod, "_LIST_ITEMS_MAX_ROWS_PER_STATEMENT", 40)
        monkeypatch.setattr(store_mod, "_LIST_ITEMS_MAX_RAW_ROWS_PER_CALL", 120)
        budget_captured: list[tuple[str, int | None]] = []

        def _run_over_budget() -> None:
            with pytest.raises(OmnigentError) as exc_info:
                conversation_store.list_items(over_budget.id, limit=10)
            assert exc_info.value.code == ErrorCode.CONFLICT

        budget_captured = _captured_item_statements(conversation_store, _run_over_budget)
        limits = [lim for _, lim in budget_captured if lim is not None]
        assert len(limits) == len(budget_captured) and len(limits) <= 5
        assert sum(limits) <= 120

        # When the budget covers the hidden run plus target + sentinel, the page succeeds cleanly.
        monkeypatch.setattr(store_mod, "_LIST_ITEMS_MAX_RAW_ROWS_PER_CALL", 165)
        ok_page = conversation_store.list_items(over_budget.id, limit=10)
        assert len(ok_page.data) == 10 and ok_page.has_more is True


# ── Conversation ID / response ID lookups ────────────


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
@pytest.mark.parametrize("force_fallback", [False, True], ids=["default", "fallback"])
def test_search(
    request: pytest.FixtureRequest,
    store_fixture: str,
    force_fallback: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)
    if force_fallback:
        monkeypatch.setattr(
            "omnigent.stores.conversation_store.sqlalchemy_store._supports_fts5",
            lambda _dialect: False,
        )
    conv = conversation_store.create_conversation()
    _grant_search_access(conversation_store.storage_location, conv.id)
    persisted = conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_s1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "weather in Paris"}],
                ),
                created_by=_SEARCHER,
            ),
            NewConversationItem(
                type="message",
                response_id="resp_s1",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "sunny and warm"}],
                    agent="test-agent",
                ),
            ),
        ],
    )
    with recorded_statements(
        engines=[conversation_store._engine, conversation_store._conv_engine]
    ) as statements:
        results = conversation_store.search("Paris", accessible_by=_SEARCHER)
    assert results == persisted[:1]
    reads = [
        statement for statement in statements if statement.lstrip().upper().startswith("SELECT")
    ]
    assert len(reads) == 4, reads
    payload_reads = [
        statement
        for statement in reads
        if "conversation_items.data" in statement.partition("FROM")[0]
    ]
    assert len(payload_reads) == 1, reads
    projection = payload_reads[0].partition("FROM")[0]
    assert "search_text" not in projection
    assert "position" not in projection

    results = conversation_store.search("sunny", accessible_by=_SEARCHER)
    assert results == persisted[1:]

    assert conversation_store.search("nonexistent", accessible_by=_SEARCHER) == []


def test_search_scoped_to_conversation(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    conv1 = conversation_store.create_conversation()
    conv2 = conversation_store.create_conversation()
    _grant_search_access(db_uri, conv1.id, conv2.id)
    conversation_store.append(
        conv1.id,
        [
            NewConversationItem(
                type="message",
                response_id="r1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hello world"}],
                ),
            ),
        ],
    )
    conversation_store.append(
        conv2.id,
        [
            NewConversationItem(
                type="message",
                response_id="r2",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hello universe"}],
                ),
            ),
        ],
    )
    # Unscoped: both match "hello"
    assert len(conversation_store.search("hello", accessible_by=_SEARCHER)) == 2

    # Scoped: only one per conversation
    assert (
        len(conversation_store.search("hello", conversation_id=conv1.id, accessible_by=_SEARCHER))
        == 1
    )
    assert (
        len(conversation_store.search("hello", conversation_id=conv2.id, accessible_by=_SEARCHER))
        == 1
    )


def test_search_function_call_item(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """FTS indexes function_call items by name and arguments."""
    conv = conversation_store.create_conversation()
    _grant_search_access(db_uri, conv.id)
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_fc",
                data=FunctionCallData(
                    agent="test-agent",
                    name="get_weather",
                    arguments='{"city": "Tokyo"}',
                    call_id="call_1",
                ),
            ),
        ],
    )
    assert len(conversation_store.search("get_weather", accessible_by=_SEARCHER)) == 1
    assert len(conversation_store.search("Tokyo", accessible_by=_SEARCHER)) == 1
    assert conversation_store.search("nonexistent", accessible_by=_SEARCHER) == []


def test_list_conversations_search_query_matches_content(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``list_conversations(search_query=...)`` matches conversations
    whose title OR item content contains the query substring.

    :param conversation_store: The conversation store fixture.
    """
    conv_title = conversation_store.create_conversation()
    conversation_store.update_conversation(conv_title.id, title="deployment runbook")

    conv_content = conversation_store.create_conversation()
    conversation_store.update_conversation(conv_content.id, title="General chat")
    conversation_store.append(
        conv_content.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_gc1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "fix the deployment pipeline"}],
                ),
            ),
        ],
    )

    conv_neither = conversation_store.create_conversation()
    conversation_store.update_conversation(conv_neither.id, title="Unrelated session")

    page = conversation_store.list_conversations(search_query="deployment")
    matched_ids = {c.id for c in page.data}
    assert conv_title.id in matched_ids, "title match should be included"
    assert conv_content.id in matched_ids, "content match should be included"
    assert conv_neither.id not in matched_ids, "non-matching conversation excluded"


def test_list_conversations_search_scope_splits_title_and_content_matches(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``search_scope`` returns disjoint title and content groups of one search.

    A session matching in both its title and content is a title match only,
    and each group pages with the ordinary cursor.

    :param conversation_store: The conversation store fixture.
    """

    def add_message(conversation_id: str, text: str) -> None:
        conversation_store.append(
            conversation_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"resp_{conversation_id}",
                    data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
                ),
            ],
        )

    title_only = conversation_store.create_conversation()
    conversation_store.update_conversation(title_only.id, title="Kestrel plan")
    title_and_content = conversation_store.create_conversation()
    conversation_store.update_conversation(title_and_content.id, title="kestrel notes")
    add_message(title_and_content.id, "more kestrel detail")
    content_ids = []
    for index in range(3):
        content_only = conversation_store.create_conversation()
        conversation_store.update_conversation(content_only.id, title=f"Sync {index}")
        add_message(content_only.id, "the kestrel checklist")
        content_ids.append(content_only.id)
    unrelated = conversation_store.create_conversation()
    conversation_store.update_conversation(unrelated.id, title="Unrelated")

    def page_through(scope: str) -> list[Conversation]:
        """Read every match of ``scope`` two rows at a time."""
        rows: list[Conversation] = []
        after: str | None = None
        while True:
            page = conversation_store.list_conversations(
                search_query="kestrel", search_scope=scope, limit=2, after=after
            )
            rows.extend(page.data)
            if not page.has_more:
                return rows
            after = page.last_id

    title_rows = page_through("title")
    assert sorted(c.id for c in title_rows) == sorted([title_only.id, title_and_content.id])
    # The title already shows the hit, so the title group skips snippets.
    assert all(c.search_snippet is None for c in title_rows)

    content_rows = page_through("content")
    # Paging walks the same order as one unpaged read, with no repeats or gaps.
    unpaged = conversation_store.list_conversations(search_query="kestrel", search_scope="content")
    assert [c.id for c in content_rows] == [c.id for c in unpaged.data]
    assert sorted(c.id for c in content_rows) == sorted(content_ids)
    assert all(c.search_snippet for c in content_rows)

    all_ids = {c.id for c in conversation_store.list_conversations(search_query="kestrel").data}
    assert all_ids == {title_only.id, title_and_content.id, *content_ids}

    with pytest.raises(ValueError, match="search_scope"):
        conversation_store.list_conversations(search_query="kestrel", search_scope="body")


@pytest.mark.parametrize("query", ["50%", "a_b", "x/y"])
def test_list_conversations_search_matches_like_wildcards_literally(
    conversation_store: SqlAlchemyConversationStore,
    query: str,
) -> None:
    """
    ``%``, ``_`` and the escape character in a search match only themselves,
    in titles, content and the content snippet.

    :param conversation_store: The conversation store fixture.
    :param query: A search containing a LIKE wildcard or the escape character.
    """
    title_hit = conversation_store.create_conversation()
    conversation_store.update_conversation(title_hit.id, title=f"Plan {query} rollout")
    content_hit = conversation_store.create_conversation()
    conversation_store.update_conversation(content_hit.id, title="Notes")
    conversation_store.append(
        content_hit.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_wildcard_hit",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": f"ship {query} today"}]
                ),
            ),
        ],
    )
    # Each would match if the query's wildcard or escape character were active.
    near_miss = query.replace("%", "0").replace("_", "-").replace("/", "")
    decoy = conversation_store.create_conversation()
    conversation_store.update_conversation(decoy.id, title=f"Plan {near_miss} rollout")
    conversation_store.append(
        decoy.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_wildcard_decoy",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"ship {near_miss} today"}],
                ),
            ),
        ],
    )

    by_id = {c.id: c for c in conversation_store.list_conversations(search_query=query).data}
    assert set(by_id) == {title_hit.id, content_hit.id}
    snippet = by_id[content_hit.id].search_snippet
    assert snippet is not None
    assert query in snippet


def test_list_conversations_search_query_content_only(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A conversation with no title but matching item content is
    returned by ``search_query``.

    :param conversation_store: The conversation store fixture.
    """
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_co1",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "the server is healthy"}],
                    agent="test-agent",
                ),
            ),
        ],
    )

    page = conversation_store.list_conversations(search_query="healthy")
    assert len(page.data) == 1
    assert page.data[0].id == conv.id


def test_list_conversations_search_snippet_on_content_match(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A content match carries a ``search_snippet`` excerpt of the matching
    text; a title-only match leaves it ``None``.

    :param conversation_store: The conversation store fixture.
    """
    conv_content = conversation_store.create_conversation()
    conversation_store.update_conversation(conv_content.id, title="General chat")
    conversation_store.append(
        conv_content.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_snip1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "please fix the deployment pipeline"}],
                ),
            ),
        ],
    )

    conv_title = conversation_store.create_conversation()
    conversation_store.update_conversation(conv_title.id, title="deployment runbook")

    by_id = {
        c.id: c for c in conversation_store.list_conversations(search_query="deployment").data
    }
    # Content match: snippet present and contains the query term.
    assert by_id[conv_content.id].search_snippet is not None
    assert "deployment" in by_id[conv_content.id].search_snippet.lower()
    # Title-only match: no snippet (the title already shows the hit).
    assert by_id[conv_title.id].search_snippet is None


def test_list_conversations_search_snippet_absent_without_query(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Non-search listings never populate ``search_snippet``.

    :param conversation_store: The conversation store fixture.
    """
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_snip2",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hello world"}],
                ),
            ),
        ],
    )
    page = conversation_store.list_conversations()
    assert all(c.search_snippet is None for c in page.data)


def _captured_sql(store: SqlAlchemyConversationStore, run) -> list[str]:
    """
    Capture every SQL statement the conversation engine executes during ``run``.

    Attaches a ``before_cursor_execute`` listener to the store's conversation
    engine, invokes ``run()``, then detaches. Used to assert which session-level
    SET statements the search path emits.
    """
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(store._conv_engine, "before_cursor_execute", _before)
    try:
        run()
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", _before)
    return statements


@pytest.mark.databricks
def test_list_conversations_search_sets_statement_timeout(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A content search bounds itself with ``SET LOCAL statement_timeout`` on
    Postgres, so an unindexed scan can't run unbounded (the query runs in a
    worker thread a client disconnect wouldn't stop).

    Postgres-only: SQLite has no ``statement_timeout``; the search path skips
    the SET there, which the companion assertion below guards.
    """
    if conversation_store._conv_engine.dialect.name != "postgresql":
        pytest.skip("statement_timeout is a Postgres feature")

    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(conv.id, title="deployment runbook")

    statements = _captured_sql(
        conversation_store,
        lambda: conversation_store.list_conversations(search_query="deployment"),
    )
    assert any("statement_timeout" in s.lower() for s in statements), statements


def test_list_conversations_no_search_skips_statement_timeout(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A plain (non-search) listing never sets ``statement_timeout``.

    Ordinary pagination is indexed and fast; bounding it could abort a
    legitimately larger page. Holds on every dialect — the SET is gated on
    ``search_query`` being set, not just on Postgres.
    """
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(conv.id, title="deployment runbook")

    statements = _captured_sql(
        conversation_store,
        lambda: conversation_store.list_conversations(),
    )
    assert not any("statement_timeout" in s.lower() for s in statements), statements


def test_list_conversations_search_content_match_is_correlated(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The content-search predicate is a correlated ``EXISTS``, not an
    uncorrelated ``id IN (SELECT DISTINCT ...)``.

    The IN form materializes the match set for the entire workspace before the
    outer query discards the rows the caller cannot see, so on a large
    ``conversation_items`` table it scans everything regardless of how few
    conversations the caller can actually access. Correlating on
    ``conversation_id`` keeps each probe on the
    ``(workspace_id, conversation_id)`` index. Asserted on the emitted SQL
    because the difference is a query-plan property, not an observable result
    difference — the two forms return identical rows.
    """
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_corr1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "fix the deployment pipeline"}],
                ),
            ),
        ],
    )

    statements = _captured_sql(
        conversation_store,
        lambda: conversation_store.list_conversations(search_query="deployment"),
    )
    select_sql = " ".join(s for s in statements if "conversation_items" in s).lower()
    assert "exists" in select_sql, select_sql
    assert "conversation_items.conversation_id = conversations.id" in select_sql, select_sql
    # The uncorrelated form is what this guards against.
    assert "distinct conversation_items.conversation_id" not in select_sql, select_sql


def test_search_predicate_avoids_the_trigram_index_expression(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Content search matches with ``ILIKE`` on the raw column, never
    ``lower(search_text) LIKE``.

    ``lower(search_text)`` is exactly the expression the pg_trgm index
    (migration ``d5e9f1a2b3c4``) is built on. Writing the predicate that way
    makes the planner prefer that index, which scans every item in the
    workspace out of a multi-GB index rather than probing the handful of
    conversations the query is scoped to. ILIKE is the same case-insensitive
    substring match but cannot match the index expression, so the scoped btree
    probe wins. Covers both the list predicate and the snippet lookup, since
    both run on a search request.
    """
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_ilike1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "fix the DEPLOYMENT pipeline"}],
                ),
            ),
        ],
    )

    # Case-insensitivity is the behavioural contract and holds on every dialect
    # (row stored as "DEPLOYMENT", queried as "deployment").
    page = conversation_store.list_conversations(search_query="deployment")
    assert conv.id in {c.id for c in page.data}

    # The SQL-shape guarantee is Postgres-specific: SQLAlchemy emits native
    # ILIKE there, while SQLite (which has no trigram index to avoid) compiles
    # ILIKE down to lower(...) LIKE lower(...).
    if conversation_store._conv_engine.dialect.name != "postgresql":
        return

    statements = _captured_sql(
        conversation_store,
        lambda: conversation_store.list_conversations(search_query="deployment"),
    )
    item_sql = " ".join(s for s in statements if "conversation_items" in s).lower()
    assert "ilike" in item_sql, item_sql
    assert "lower(conversation_items.search_text)" not in item_sql, item_sql


def test_list_conversations_search_snippet_uses_earliest_match(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    With multiple matching turns, the snippet comes from the earliest one.

    Exercises the ``MIN(position)`` join path: two turns match the query;
    the snippet must be built from the first turn's text, not a later one.

    :param conversation_store: The conversation store fixture.
    """
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_early",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "deployment first mention"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_late",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "deployment second mention"}],
                    agent="test-agent",
                ),
            ),
        ],
    )

    by_id = {
        c.id: c for c in conversation_store.list_conversations(search_query="deployment").data
    }
    snippet = by_id[conv.id].search_snippet
    assert snippet is not None
    assert "first mention" in snippet
    assert "second mention" not in snippet


def test_list_conversations_excludes_archived_by_default(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``list_conversations`` hides archived rows unless
    ``include_archived=True``.

    Two conversations, one archived: the default listing returns only
    the active one; ``include_archived=True`` returns both. This is the
    exact contract the sidebar's default view and "Show archived"
    toggle depend on. A failure means archived sessions either leak
    into the default sidebar (filter not applied) or can never be
    surfaced (toggle has no effect).
    """
    active = conversation_store.create_conversation()
    archived = conversation_store.create_conversation()
    conversation_store.update_conversation(archived.id, archived=True)

    default_ids = {c.id for c in conversation_store.list_conversations().data}
    assert active.id in default_ids, "active session must appear in the default listing"
    assert archived.id not in default_ids, "archived session must be hidden by default"

    all_ids = {c.id for c in conversation_store.list_conversations(include_archived=True).data}
    assert all_ids >= {active.id, archived.id}, (
        f"include_archived=True must return both active and archived sessions; got {all_ids}"
    )


def test_list_conversations_kind_filter_returns_only_matching(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``kind`` filtering (derived from ``parent_conversation_id``) returns exactly
    the default rows or exactly the sub-agent rows.

    A top-level and a sub-agent conversation must land in the right bucket,
    ``kind=None`` must return both, and the sub-agent must never appear in the
    default listing (the sidebar's view).
    """
    top = conversation_store.create_conversation(kind="default", title="top")
    parent = conversation_store.create_conversation(kind="default", title="parent")
    child = conversation_store.create_conversation(
        kind="sub_agent", title="child", parent_conversation_id=parent.id
    )

    default_ids = {c.id for c in conversation_store.list_conversations(kind="default").data}
    sub_ids = {c.id for c in conversation_store.list_conversations(kind="sub_agent").data}
    any_ids = {c.id for c in conversation_store.list_conversations(kind=None).data}

    assert default_ids == {top.id, parent.id}, (
        f"kind=default must return only top-level rows; got {default_ids}"
    )
    assert sub_ids == {child.id}, f"kind=sub_agent must return only children; got {sub_ids}"
    assert child.id not in default_ids, "sub-agent must never appear in the default listing"
    assert any_ids >= {top.id, parent.id, child.id}, "kind=None must return every kind"


def test_list_conversations_archive_toggle_round_trips(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Archiving then unarchiving a session moves it out of and back into the
    default listing — the AP-side ``archived`` column is the source of truth.
    """
    conv = conversation_store.create_conversation(title="toggle")
    assert conv.id in {c.id for c in conversation_store.list_conversations().data}

    archived = conversation_store.update_conversation(conv.id, archived=True)
    assert archived is not None and archived.archived is True
    assert conv.id not in {c.id for c in conversation_store.list_conversations().data}

    unarchived = conversation_store.update_conversation(conv.id, archived=False)
    assert unarchived is not None and unarchived.archived is False
    assert conv.id in {c.id for c in conversation_store.list_conversations().data}


# ── Delete ───────────────────────────────────────────


@pytest.mark.parametrize("prior_claim", [None, "previous-move"])
@pytest.mark.parametrize("split_database", [False, True])
def test_restore_startup_failure_requires_its_move_claim(
    db_uri: str, tmp_path: Path, prior_claim: str | None, split_database: bool
) -> None:
    store = SqlAlchemyConversationStore(
        db_uri, f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None
    )
    details = {
        **dict.fromkeys(STARTUP_FAILURE_DETAIL_LABEL_KEYS, "cause"),
        STARTUP_FAILURE_SETTLED_BY_LABEL: prior_claim or "",
    }
    failure = {STARTUP_LABEL: "failed", **details}
    if prior_claim is not None:
        failure[STARTUP_SETTLED_BY_LABEL] = prior_claim
    source = store.create_conversation(runner_id="my-move", labels={"kept": "yes", **failure})
    store.set_labels(source.id, {STARTUP_LABEL: "withdrawn", STARTUP_SETTLED_BY_LABEL: "my-move"})

    assert store.restore_startup_failure(source.id, failure, expected_runner_id="my-move")
    # Only the restored attempt may finish deferred diagnostics.
    late = {**details, STARTUP_FAILURE_SETTLED_BY_LABEL: "" if prior_claim else "my-move"}
    with recorded_statements(engines=[store._conv_engine]) as statements:
        store.set_labels(source.id, late)
    assert not any(is_write_statement(statement) for statement in statements)
    assert store.get_conversation(source.id).labels == {"kept": "yes", **failure}
    details[STARTUP_FAILURE_DETAIL_LABEL_KEYS[0]] = "provider hint"
    store.set_labels(source.id, details)
    assert store.get_conversation(source.id).labels == {"kept": "yes", **failure, **details}

    store.replace_runner_id(source.id, "later-move")
    store.set_labels(source.id, {STARTUP_LABEL: "pending"})
    before = store.get_conversation(source.id)
    with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
        assert not store.restore_startup_failure(source.id, failure, expected_runner_id="my-move")
        store.set_labels(source.id, details)
    assert not any(is_write_statement(statement) for statement in statements)
    assert store.get_conversation(source.id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["root", "descendant"])
async def test_delete_serializes_with_startup_failure_labels(
    conversation_store: SqlAlchemyConversationStore, target: str
) -> None:
    """A failure writer racing label cleanup must find the conversation deleted."""
    from sqlalchemy import func, select

    from omnigent.db.db_models import SqlConversationLabel
    from omnigent.stores.conversation_store import ConversationNotFoundError

    store = conversation_store
    root = store.create_conversation(labels={"kept-until-delete": "yes"})
    child = store.create_conversation(parent_conversation_id=root.id)
    doomed_id = root.id if target == "root" else child.id
    cleaning, release, attempted, finished = (threading.Event() for _ in range(4))
    writer_thread: int | None = None

    def pause_label_cleanup(_conn, _cursor, statement, *_args):
        if statement.startswith("DELETE FROM conversation_labels"):
            cleaning.set()
            assert release.wait(10)

    def observe_writer_lock(_conn, _cursor, statement, *_args):
        if threading.get_ident() == writer_thread and (
            statement.startswith("BEGIN IMMEDIATE") or "FROM conversations " in statement
        ):
            attempted.set()

    def write_failure() -> None:
        nonlocal writer_thread
        writer_thread = threading.get_ident()
        try:
            store.set_labels(
                doomed_id, {STARTUP_LABEL: "failed", STARTUP_FAILURE_DETAIL_LABEL_KEYS[0]: "cause"}
            )
        finally:
            finished.set()

    event.listen(store._conv_engine, "after_cursor_execute", pause_label_cleanup)
    event.listen(store._conv_engine, "before_cursor_execute", observe_writer_lock)
    deletion = asyncio.create_task(store.delete_conversation(root.id))
    writer = None
    try:
        assert await asyncio.to_thread(cleaning.wait, 10)
        writer = asyncio.create_task(asyncio.to_thread(write_failure))
        assert await asyncio.to_thread(attempted.wait, 10)
        completed_during_delete = await asyncio.to_thread(finished.wait, 0.5)
    finally:
        release.set()
        await deletion
        results = await asyncio.gather(writer, return_exceptions=True) if writer else []
        event.remove(store._conv_engine, "after_cursor_execute", pause_label_cleanup)
        event.remove(store._conv_engine, "before_cursor_execute", observe_writer_lock)
    with store._conv_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(SqlConversationLabel)) == 0
    assert not completed_during_delete
    assert len(results) == 1 and isinstance(results[0], ConversationNotFoundError), results


@pytest.mark.asyncio
async def test_delete_conversation(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    conversation_store.set_session_todos(
        conv.id, [{"content": "late", "status": "pending", "activeForm": "waiting"}]
    )
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_del",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "bye"}]),
            ),
        ],
    )
    assert await conversation_store.delete_conversation(conv.id) is True
    assert conversation_store.get_conversation(conv.id) is None
    assert conversation_store.list_items(conv.id).data == []
    assert not conversation_store.set_session_todos(conv.id, [])
    assert await conversation_store.delete_conversation(conv.id) is False


@pytest.mark.asyncio
async def test_delete_conversation_with_items(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting a conversation with items removes the conversation and all its items.

    :param conversation_store: The conversation store fixture.
    """
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_x",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hi"}],
                ),
            ),
        ],
    )
    assert await conversation_store.delete_conversation(conv.id) is True
    assert conversation_store.get_conversation(conv.id) is None


@pytest.mark.asyncio
async def test_delete_conversation_scopes_policy_cleanup(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Session deletion constrains policy scope so it seeks ix_policies_scope_session."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlPolicy
    from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

    doomed = conversation_store.create_conversation(title="doomed")
    kept = conversation_store.create_conversation(title="kept")
    policy_store = SqlAlchemyPolicyStore(db_uri)
    doomed_policy = policy_store.create("1" * 32, doomed.id, "p", "python", "mod.fn")
    kept_policy = policy_store.create("2" * 32, kept.id, "p", "python", "mod.fn")
    default_policy = policy_store.create_default("3" * 32, "p", "python", "mod.fn")

    engine = get_or_create_engine(db_uri)
    deletes: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("DELETE FROM POLICIES"):
            deletes.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await conversation_store.delete_conversation(doomed.id) is True
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert len(deletes) == 1
    assert "scope" in deletes[0]
    with engine.begin() as connection:
        remaining = {row[0] for row in connection.execute(select(SqlPolicy.id)).fetchall()}
    assert remaining == {kept_policy.id, default_policy.id}
    assert doomed_policy.id not in remaining


@pytest.mark.asyncio
async def test_bounded_delete_conversation_pages_children_and_tears_down_host(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded delete_conversation drains comments/policies/permissions in <=200-key pages
    and skips the redundant host-unbind UPDATE during unused sandbox teardown."""
    from sqlalchemy import insert as sa_insert
    from sqlalchemy import select as sa_select

    from omnigent.db.db_models import (
        SqlComment,
        SqlConversationMetadata,
        SqlHost,
        SqlPolicy,
        SqlSessionPermission,
    )
    from omnigent.db.enum_codecs import (
        encode_comment_status,
        encode_policy_scope,
        encode_policy_type,
    )

    engine = conversation_store._engine
    dialect_name = engine.dialect.name

    def _seed_subtree(tag: str, *, num_children: int = 24) -> tuple[str, str, list[str], str]:
        """Seed a (1 + num_children)-session subtree + kept session + sandbox host + ws 7."""
        host_id = f"99{tag[:2]}{'0' * 28}"
        with engine.begin() as conn:
            conn.execute(
                sa_insert(SqlHost),
                [
                    {
                        "workspace_id": 0,
                        "host_id": host_id,
                        "user_id": "user-1",
                        "name": f"sandbox-{tag}",
                        "status": 1,
                        "created_at": 1,
                        "updated_at": 1,
                        "sandbox_provider": "modal",
                        "sandbox_id": f"sbx-{tag}",
                    }
                ],
            )
        root = conversation_store.create_conversation(
            title=f"root-{tag}", host_id=host_id, workspace="/work"
        )
        kept = conversation_store.create_conversation(title=f"kept-{tag}")
        # Default 24 children -> 25 sessions (>20 UNION batch: 20 + 5):
        # - root: 0 comments/policies/permissions (empty branch)
        # - child[0]: 200 comments, 200 policies, 200 permissions (exact page boundary)
        # - child[1]: 450 comments, 250 policies, 250 permissions (multi-page tail)
        # - child[2..]: 0-2 comments/policies/permissions each
        children = [
            conversation_store.create_conversation(
                title=f"child-{tag}-{idx}",
                parent_conversation_id=root.id,
                host_id=host_id,
                workspace="/work",
            )
            for idx in range(num_children)
        ]
        subtree_ids = [root.id, *(c.id for c in children)]
        shared_comment_id = f"{'a' * 30}{tag[:2]}"
        comment_rows: list[dict[str, Any]] = []
        policy_rows: list[dict[str, Any]] = []
        perm_rows: list[dict[str, Any]] = []
        c_seq = 1
        p_seq = 1

        def _add_comments(ws: int, cid: str, count: int, include_shared: bool = False) -> None:
            nonlocal c_seq
            open_status = encode_comment_status("draft")
            if include_shared:
                comment_rows.append(
                    {
                        "workspace_id": ws,
                        "conversation_id": cid,
                        "id": shared_comment_id,
                        "path": "a.md",
                        "body": "shared-id",
                        "status": open_status,
                        "start_index": 0,
                        "end_index": 1,
                        "created_at": 1,
                        "updated_at": 1,
                    }
                )
            for _ in range(count):
                comment_rows.append(
                    {
                        "workspace_id": ws,
                        "conversation_id": cid,
                        "id": f"c{tag[1:2]}{c_seq:030x}",
                        "path": "a.md",
                        "body": "b",
                        "status": open_status,
                        "start_index": 0,
                        "end_index": 1,
                        "created_at": 1,
                        "updated_at": 1,
                    }
                )
                c_seq += 1

        def _add_policies(ws: int, cid: str | None, scope: str, count: int) -> None:
            nonlocal p_seq
            encoded_scope = encode_policy_scope(scope)
            encoded_type = encode_policy_type("python")
            for _ in range(count):
                pid = f"f{tag[1:2]}{p_seq:030x}"
                policy_rows.append(
                    {
                        "workspace_id": ws,
                        "id": pid,
                        "scope": encoded_scope,
                        "session_id": cid,
                        "name": f"p-{tag}-{p_seq}",
                        "type": encoded_type,
                        "handler": "mod.fn",
                        "enabled": True,
                        "created_at": 1,
                        "updated_at": 1,
                    }
                )
                p_seq += 1

        def _add_perms(ws: int, cid: str, count: int) -> None:
            for idx in range(count):
                perm_rows.append(
                    {
                        "workspace_id": ws,
                        "user_id": f"u-{tag}-{idx:04d}",
                        "conversation_id": cid,
                        "level": 1,
                    }
                )

        # Exact-page child (200) and multi-page child (450 / 250 / 250), plus shared comment id.
        _add_comments(0, children[0].id, 199, include_shared=True)
        _add_comments(0, children[1].id, 450)
        _add_policies(0, children[0].id, "session", 200)
        _add_policies(0, children[1].id, "session", 250)
        _add_perms(0, children[0].id, 200)
        _add_perms(0, children[1].id, 250)
        for idx, child in enumerate(children[2:]):
            _add_comments(0, child.id, (idx % 3))
            _add_policies(0, child.id, "session", (idx % 2))
            _add_perms(0, child.id, (idx % 2))

        # Kept session (shares the exact same comment id!), default policy, and workspace 7 rows.
        _add_comments(0, kept.id, 3, include_shared=True)
        _add_policies(0, kept.id, "session", 2)
        _add_policies(0, None, "default", 1)
        _add_perms(0, kept.id, 2)
        # Same conversation_id in workspace 7 must stay untouched.
        _add_comments(7, children[0].id, 2)
        _add_policies(7, children[0].id, "session", 2)
        _add_perms(7, children[0].id, 2)

        with engine.begin() as conn:
            for start in range(0, len(comment_rows), 500):
                conn.execute(sa_insert(SqlComment), comment_rows[start : start + 500])
            for start in range(0, len(policy_rows), 500):
                conn.execute(sa_insert(SqlPolicy), policy_rows[start : start + 500])
            for start in range(0, len(perm_rows), 500):
                conn.execute(sa_insert(SqlSessionPermission), perm_rows[start : start + 500])
        return root.id, kept.id, subtree_ids, host_id

    def _counts_for(
        subtree_ids: list[str], kept_id: str, host_id: str
    ) -> tuple[int, int, int, int, int, int, int, int, int, int, bool]:
        with engine.connect() as conn:
            ws0_c = conn.execute(
                sa_select(SqlComment.id).where(
                    SqlComment.workspace_id == 0, SqlComment.conversation_id.in_(subtree_ids)
                )
            ).all()
            ws0_p = conn.execute(
                sa_select(SqlPolicy.id).where(
                    SqlPolicy.workspace_id == 0, SqlPolicy.session_id.in_(subtree_ids)
                )
            ).all()
            ws0_perm = conn.execute(
                sa_select(SqlSessionPermission.user_id).where(
                    SqlSessionPermission.workspace_id == 0,
                    SqlSessionPermission.conversation_id.in_(subtree_ids),
                )
            ).all()
            ws0_meta = conn.execute(
                sa_select(SqlConversationMetadata.id).where(
                    SqlConversationMetadata.workspace_id == 0,
                    SqlConversationMetadata.id.in_(subtree_ids),
                )
            ).all()
            kept_c = conn.execute(
                sa_select(SqlComment.id).where(
                    SqlComment.workspace_id == 0, SqlComment.conversation_id == kept_id
                )
            ).all()
            kept_p = conn.execute(
                sa_select(SqlPolicy.id).where(
                    SqlPolicy.workspace_id == 0, SqlPolicy.session_id == kept_id
                )
            ).all()
            kept_perm = conn.execute(
                sa_select(SqlSessionPermission.user_id).where(
                    SqlSessionPermission.workspace_id == 0,
                    SqlSessionPermission.conversation_id == kept_id,
                )
            ).all()
            ws7_c = conn.execute(
                sa_select(SqlComment.id).where(
                    SqlComment.workspace_id == 7, SqlComment.conversation_id.in_(subtree_ids)
                )
            ).all()
            ws7_p = conn.execute(
                sa_select(SqlPolicy.id).where(
                    SqlPolicy.workspace_id == 7, SqlPolicy.session_id.in_(subtree_ids)
                )
            ).all()
            ws7_perm = conn.execute(
                sa_select(SqlSessionPermission.user_id).where(
                    SqlSessionPermission.workspace_id == 7,
                    SqlSessionPermission.conversation_id.in_(subtree_ids),
                )
            ).all()
            host_row = conn.execute(
                sa_select(SqlHost.deleted_at).where(
                    SqlHost.workspace_id == 0, SqlHost.host_id == host_id
                )
            ).one()
            return (
                len(ws0_c),
                len(ws0_p),
                len(ws0_perm),
                len(ws0_meta),
                len(kept_c),
                len(kept_p),
                len(kept_perm),
                len(ws7_c),
                len(ws7_p),
                len(ws7_perm),
                host_row[0] is not None,
            )

    def _classify(
        stmts: list[tuple[str, Any]],
    ) -> tuple[list[tuple[str, Any]], list[tuple[str, Any]], list[tuple[str, Any]]]:
        sels = [(s, p) for s, p in stmts if s.lstrip().upper().startswith(("SELECT", "(SELECT"))]
        dels = [(s, p) for s, p in stmts if s.lstrip().upper().startswith("DELETE")]
        upds = [(s, p) for s, p in stmts if s.lstrip().upper().startswith("UPDATE")]
        return sels, dels, upds

    # Run legacy path (flag OFF) vs bounded path (flag ON) on identical subtrees.
    off_root, off_kept, off_subtree, off_host = _seed_subtree("01")
    on_root, on_kept, on_subtree, on_host = _seed_subtree("02")
    meta_tables = (
        "comments",
        "policies",
        "session_permissions",
        "omnigent_conversation_metadata",
        "hosts",
    )

    with serving_features(set()) as active:
        active.discard(Feature.BOUNDED_STORE_READS)
        with _capture_sql_with_params(engine) as off_stmts:
            assert await conversation_store.delete_conversation(off_root) is True
        off_selects, _, off_updates = _classify(off_stmts)

        off_counts = _counts_for(off_subtree, off_kept, off_host)
        assert off_counts == (0, 0, 0, 0, 4, 2, 2, 2, 2, 2, True)
        # Legacy path issues the unbind UPDATE on omnigent_conversation_metadata, ZERO child
        # SELECT probes, and no hints on metadata/child tables owned by delete_metadata.
        assert any("omnigent_conversation_metadata" in s for s, _ in off_updates)
        assert not any(
            any(f"FROM {tbl}" in s for tbl in ("comments", "policies", "session_permissions"))
            for s, _ in off_selects
        )
        assert all(
            "FORCE INDEX" not in s
            for s, _ in off_selects
            if any(f"FROM {tbl}" in s for tbl in meta_tables)
        )

        active.add(Feature.BOUNDED_STORE_READS)
        child_txn_rows: list[int] = []
        pending_child_rows: dict[Any, int] = {}

        def _count_child_del(conn: Any, cursor: Any, stmt: str, *_args: Any) -> None:
            if stmt.lstrip().upper().startswith("DELETE") and any(
                f"FROM {t}" in stmt for t in ("comments", "policies", "session_permissions")
            ):
                pending_child_rows[conn] = pending_child_rows.get(conn, 0) + max(
                    cursor.rowcount, 0
                )

        def _on_child_commit(conn: Any) -> None:
            deleted_in_txn = pending_child_rows.pop(conn, 0)
            if deleted_in_txn:
                child_txn_rows.append(deleted_in_txn)

        event.listen(engine, "after_cursor_execute", _count_child_del)
        event.listen(engine, "commit", _on_child_commit)
        try:
            with _capture_sql_with_params(engine) as on_stmts:
                assert await conversation_store.delete_conversation(on_root) is True
        finally:
            event.remove(engine, "after_cursor_execute", _count_child_del)
            event.remove(engine, "commit", _on_child_commit)
        on_selects, on_deletes, on_updates = _classify(on_stmts)

        on_counts = _counts_for(on_subtree, on_kept, on_host)
        assert on_counts == off_counts

        # Verify zero volatile host-unbind UPDATE on omnigent_conversation_metadata.
        assert not any("omnigent_conversation_metadata" in s for s, _ in on_updates)

        # Verify every committed child-delete transaction deletes at most 200 total rows.
        assert child_txn_rows and max(child_txn_rows) <= 200

        # Verify bounded probe queries use UNION ALL / equality seeks with <= 20 branches and
        # LIMIT 200 (no IN before ORDER BY ... LIMIT) and MySQL FORCE INDEX hints.
        for tbl, hint in (
            ("FROM comments", "FORCE INDEX (PRIMARY)"),
            ("FROM policies", "FORCE INDEX (ix_policies_scope_session)"),
            ("FROM session_permissions", "FORCE INDEX (ix_session_permissions_conversation_id)"),
        ):
            probes = [(s, p) for s, p in on_selects if tbl in s]
            assert probes, f"expected probe SELECTs on {tbl}"
            assert any("UNION ALL" in s for s, _ in probes)
            for stmt, params in probes:
                assert "conversation_id IN" not in stmt
                assert "session_id IN" not in stmt
                limits = _extract_sql_limits(stmt, params)
                assert limits and all(val == 200 for val in limits)
                assert len(limits) <= 20 and sum(limits) <= 4_000
                if dialect_name == "mysql":
                    assert hint in stmt

        # Verify every DELETE targets exact PKs in <= 200-key batches and uses MySQL hints.
        comment_dels = [(s, p) for s, p in on_deletes if "FROM comments" in s]
        policy_dels = [(s, p) for s, p in on_deletes if "FROM policies" in s]
        perm_dels = [(s, p) for s, p in on_deletes if "FROM session_permissions" in s]
        meta_dels = [(s, p) for s, p in on_deletes if "FROM omnigent_conversation_metadata" in s]
        assert len(comment_dels) >= 4  # >= 650 comments across 200-row pages
        assert len(policy_dels) >= 3  # >= 450 policies across 200-row pages
        assert len(perm_dels) >= 3  # >= 450 permissions across 200-row pages
        assert len(meta_dels) == 1
        for stmt, params in comment_dels:
            assert "comments.id IN (" in stmt
            assert len(params) <= 202
            if dialect_name == "mysql":
                assert "/*+ INDEX(comments PRIMARY) */" in stmt
        for stmt, params in policy_dels:
            assert "policies.scope =" in stmt
            assert "policies.session_id =" in stmt
            assert "policies.id IN (" in stmt
            # workspace_id + scope + session_id + <=200 policy IDs = <=203 binds.
            assert len(params) <= 203
            if dialect_name == "mysql":
                assert "/*+ INDEX(policies PRIMARY) */" in stmt
        for stmt, params in perm_dels:
            assert "session_permissions.user_id IN (" in stmt
            assert len(params) <= 202
            if dialect_name == "mysql":
                assert "/*+ INDEX(session_permissions PRIMARY) */" in stmt
        if dialect_name == "mysql":
            assert "/*+ INDEX(omnigent_conversation_metadata PRIMARY) */" in meta_dels[0][0]
            assert any(
                "FORCE INDEX (ix_conversation_metadata_host_id)" in s for s, _ in on_selects
            )

        # Empty session deletion executes zero child DELETE statements.
        empty_conv = conversation_store.create_conversation(title="empty-bounded")
        with _capture_sql_with_params(engine) as empty_stmts:
            assert await conversation_store.delete_conversation(empty_conv.id) is True
        _, empty_dels, _ = _classify(empty_stmts)
        assert not any(
            tbl in s
            for s, _ in empty_dels
            for tbl in ("comments", "policies", "session_permissions")
        )

        # Late-insert race regression: a comment committed after delete_metadata commits
        # (right before the post-metadata comments probe runs) must still be drained cleanly.
        race_conv = conversation_store.create_conversation(title="late-comment-race")
        saw_meta_del = False
        race_inserted = False

        def _inject_late_comment(_conn: Any, _cur: Any, stmt: str, *_args: Any) -> None:
            nonlocal saw_meta_del, race_inserted
            upper = stmt.lstrip().upper()
            if upper.startswith("DELETE") and "FROM omnigent_conversation_metadata" in stmt:
                saw_meta_del = True
                return
            if (
                saw_meta_del
                and not race_inserted
                and upper.startswith(("SELECT", "(SELECT"))
                and "FROM comments" in stmt
            ):
                race_inserted = True
                with engine.begin() as conn:
                    conn.execute(
                        sa_insert(SqlComment),
                        [
                            {
                                "workspace_id": 0,
                                "conversation_id": race_conv.id,
                                "id": f"e{999_999:031x}",
                                "path": "late.py",
                                "body": "late-racer",
                                "status": encode_comment_status("draft"),
                                "start_index": 0,
                                "end_index": 1,
                                "created_at": 1,
                                "updated_at": 1,
                            }
                        ],
                    )

        event.listen(engine, "before_cursor_execute", _inject_late_comment)
        try:
            assert await conversation_store.delete_conversation(race_conv.id) is True
        finally:
            event.remove(engine, "before_cursor_execute", _inject_late_comment)
        assert race_inserted
        with engine.connect() as conn:
            surviving = conn.execute(
                sa_select(SqlComment.id).where(
                    SqlComment.workspace_id == 0,
                    SqlComment.conversation_id == race_conv.id,
                )
            ).all()
        assert surviving == []

        # Simulated Cloudflare D1 check on SQLite past the 95-session metadata batch limit:
        # every metadata/child SELECT & DELETE stays <= 100 binds, metadata deletes split across
        # two batches (95 + 5), and all persisted child/metadata/host outcomes match legacy.
        if dialect_name == "sqlite":
            d1_root, d1_kept, d1_subtree, d1_host = _seed_subtree("03", num_children=99)
            with (
                monkeypatch.context() as d1_mp,
                _capture_sql_with_params(engine) as d1_all_stmts,
            ):
                d1_mp.setattr(engine.dialect, "name", "cloudflare_d1")
                assert await conversation_store.delete_conversation(d1_root) is True
            d1_owned = [
                (s, p)
                for s, p in d1_all_stmts
                if s.lstrip().upper().startswith(("SELECT", "(SELECT", "DELETE"))
                and any(f"FROM {tbl}" in s for tbl in meta_tables)
            ]
            assert d1_owned
            assert all(len(p) <= 100 for _, p in d1_owned)
            d1_meta_dels = [
                (s, p)
                for s, p in d1_owned
                if s.lstrip().upper().startswith("DELETE")
                and "FROM omnigent_conversation_metadata" in s
            ]
            assert len(d1_meta_dels) == 2  # 95 + 5 sessions
            assert _counts_for(d1_subtree, d1_kept, d1_host) == off_counts


# ── List conversations pagination ────────────────────


def test_list_conversations_pagination(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    for _ in range(4):
        conversation_store.create_conversation()

    page1 = conversation_store.list_conversations(limit=2)
    assert len(page1.data) == 2
    assert page1.has_more is True

    page2 = conversation_store.list_conversations(limit=2, after=page1.last_id)
    assert len(page2.data) == 2
    assert page2.has_more is False


@pytest.mark.asyncio
async def test_list_conversations_deleted_after_cursor_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An ``after`` cursor whose row was deleted between pages raises.

    The deleted row's sort position is unknowable, so an empty page here
    would be indistinguishable from a completed enumeration — every
    ``while has_more: after = last_id`` loop would stop early and report
    success on a partial result.
    """
    for _ in range(5):
        conversation_store.create_conversation()
    page1 = conversation_store.list_conversations(limit=2, order="asc")
    assert page1.has_more is True
    assert page1.last_id is not None
    assert await conversation_store.delete_conversation(page1.last_id)

    with pytest.raises(StaleCursorError) as exc_info:
        conversation_store.list_conversations(limit=2, order="asc", after=page1.last_id)
    assert exc_info.value.cursor_id == page1.last_id


@pytest.mark.asyncio
async def test_list_conversations_deleted_before_cursor_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A ``before`` cursor whose row was deleted raises the same signal."""
    for _ in range(5):
        conversation_store.create_conversation()
    page = conversation_store.list_conversations(limit=2, order="desc")
    assert page.first_id is not None
    assert await conversation_store.delete_conversation(page.first_id)

    with pytest.raises(StaleCursorError):
        conversation_store.list_conversations(limit=2, order="desc", before=page.first_id)


@pytest.mark.asyncio
async def test_list_conversations_delete_of_non_cursor_row_keeps_paging(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting a row that is not the cursor must not disturb enumeration.

    Only the cursor row's disappearance is unrecoverable; any other
    concurrent delete just shrinks the result set, and the next page
    still returns every surviving row after the cursor.
    """
    created = [conversation_store.create_conversation().id for _ in range(6)]
    page1 = conversation_store.list_conversations(limit=2, order="asc")
    assert page1.has_more is True
    assert page1.last_id is not None
    # Delete the non-cursor row of page 1 (the cursor is last_id).
    assert page1.first_id is not None and page1.first_id != page1.last_id
    assert await conversation_store.delete_conversation(page1.first_id)

    enumerated = [c.id for c in page1.data]
    after = page1.last_id
    while True:
        page = conversation_store.list_conversations(limit=2, order="asc", after=after)
        enumerated.extend(c.id for c in page.data)
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    # Compare against the store's own single-page order, not creation order:
    # the ORDER BY tiebreaker is the row id outside SQLite, so rows sharing a
    # ``created_at`` do not come back in the order they were created.
    whole = conversation_store.list_conversations(limit=100, order="asc")
    listed = [c.id for c in whole.data if c.id in set(created)]
    walked = [cid for cid in enumerated if cid != page1.first_id]
    assert walked == listed, (
        f"the paged walk disagrees with a single-page read: {walked} vs {listed}"
    )
    assert set(listed) == set(created) - {page1.first_id}, (
        "a non-cursor delete must remove exactly that row from the listing"
    )


def test_list_conversations_order_asc(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    for _ in range(3):
        conversation_store.create_conversation()
    page_desc = conversation_store.list_conversations(order="desc")
    page_asc = conversation_store.list_conversations(order="asc")
    assert [c.id for c in page_asc.data] == list(reversed([c.id for c in page_desc.data]))


def test_list_conversations_asc_with_after_cursor(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    for _ in range(5):
        conversation_store.create_conversation()

    page1 = conversation_store.list_conversations(limit=2, order="asc")
    page2 = conversation_store.list_conversations(limit=2, order="asc", after=page1.last_id)
    page3 = conversation_store.list_conversations(limit=2, order="asc", after=page2.last_id)

    all_ids = [c.id for c in page1.data + page2.data + page3.data]
    full_asc = conversation_store.list_conversations(limit=100, order="asc")
    assert all_ids == [c.id for c in full_asc.data]


# ── list_items type filter ────────────────────────────


def test_list_items_type_filter_returns_only_matching_type(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    list_items(type=...) returns only items of the specified type,
    while list_items() without a filter returns all types.
    """
    from omnigent.entities import CompactionData

    conv = conversation_store.create_conversation()

    # Append a mix of message and compaction items
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            ),
        ],
    )
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="compaction",
                response_id="resp_001",
                data=CompactionData(
                    summary="Summary text",
                    last_item_id="7ae6efab548a4e13ae0ac9efc56d841e",
                    model="openai/gpt-4o",
                    token_count=50,
                ),
            ),
        ],
    )
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_002",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "hello"}],
                    agent="test-agent",
                ),
            ),
        ],
    )

    compaction_items = conversation_store.list_items(conv.id, type="compaction")
    message_items = conversation_store.list_items(conv.id, type="message")
    all_items = conversation_store.list_items(conv.id)

    # Only the one compaction item must be returned.
    assert len(compaction_items.data) == 1, (
        f"Expected 1 compaction item, got {len(compaction_items.data)}. "
        "Failure means type filter did not exclude message items."
    )
    assert compaction_items.data[0].type == "compaction"

    # Only message items (2) must be returned.
    assert len(message_items.data) == 2, (
        f"Expected 2 message items, got {len(message_items.data)}. "
        "Failure means type filter did not exclude the compaction item."
    )
    assert all(i.type == "message" for i in message_items.data)

    # No filter returns all 3 items.
    assert len(all_items.data) == 3, (
        f"Expected 3 total items (2 message + 1 compaction), got {len(all_items.data)}."
    )


def test_list_items_type_filter_with_order_and_limit(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    list_items(type="compaction", order="desc", limit=1) returns only
    the most recently appended compaction item.
    """
    from omnigent.entities import CompactionData

    conv = conversation_store.create_conversation()

    # Append two compaction items
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="compaction",
                response_id="resp_001",
                data=CompactionData(
                    summary="First summary",
                    last_item_id="7cd616150a23fe70bf378669c79387f2",
                    model="openai/gpt-4o",
                    token_count=100,
                ),
            ),
        ],
    )
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="compaction",
                response_id="resp_002",
                data=CompactionData(
                    summary="Second summary",
                    last_item_id="cb01aedfa2199bc66feb77ba3b82f90a",
                    model="openai/gpt-4o",
                    token_count=120,
                ),
            ),
        ],
    )

    result = conversation_store.list_items(conv.id, type="compaction", order="desc", limit=1)

    # Only one item returned (limit=1).
    assert len(result.data) == 1, f"Expected 1 item with limit=1, got {len(result.data)}."
    # The most recent compaction item (second) should be returned (order=desc).
    assert result.data[0].data.summary == "Second summary", (
        f"Expected the latest compaction item with 'Second summary', "
        f"got: {result.data[0].data.summary!r}. "
        "Failure means order=desc with limit=1 did not return the newest item."
    )


# ── Sub-agent conversation isolation ────────────────


def test_subagent_conversations_are_isolated(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Two sub-agent conversations created independently must have
    fully isolated item sets. list_items on one must never return
    items belonging to the other.

    This is the foundational invariant that prevents sub-agent
    "pollution": each sub-agent writes to its own conversation,
    and the agent loop loads history via
    ``list_items(conversation_id)`` — so items from sibling
    sub-agents are structurally invisible.

    A failure here means the WHERE clause on ``conversation_id``
    in ``list_items`` is broken, which would cause sub-agents to
    see each other's messages and produce incoherent LLM prompts.
    """
    # Sub-agents require a parent (kind="sub_agent" iff parent set). A shared
    # parent is fine — the test only asserts the two children's items are
    # isolated from each other.
    parent = conversation_store.create_conversation(kind="default")
    conv_a = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title="alpha"
    )
    conv_b = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, title="bravo"
    )

    # Append distinct items to each conversation.
    conversation_store.append(
        conv_a.id,
        [
            NewConversationItem(
                type="message",
                response_id="task_a",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "alpha input"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="task_a",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "alpha output"}],
                    agent="researcher",
                ),
            ),
        ],
    )
    conversation_store.append(
        conv_b.id,
        [
            NewConversationItem(
                type="message",
                response_id="task_b",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "bravo input"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="task_b",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "bravo output"}],
                    agent="researcher",
                ),
            ),
        ],
    )

    # List items for conv_a — must contain only alpha items.
    page_a = conversation_store.list_items(conv_a.id)
    # 2 items: user + assistant for the alpha sub-agent.
    assert len(page_a.data) == 2, (
        f"Expected 2 items in conv_a, got {len(page_a.data)}. "
        "If > 2, items from conv_b leaked into conv_a's listing."
    )
    texts_a = [item.data.content[0]["text"] for item in page_a.data]
    assert texts_a == ["alpha input", "alpha output"], (
        f"Expected alpha items only in conv_a, got {texts_a}. "
        "If bravo items appear, the conversation_id filter is broken."
    )
    # Every item must carry the correct response_id.
    for item in page_a.data:
        assert item.response_id == "task_a", (
            f"Item {item.id} in conv_a has response_id {item.response_id!r}, expected 'task_a'."
        )

    # List items for conv_b — must contain only bravo items.
    page_b = conversation_store.list_items(conv_b.id)
    # 2 items: user + assistant for the bravo sub-agent.
    assert len(page_b.data) == 2, (
        f"Expected 2 items in conv_b, got {len(page_b.data)}. "
        "If > 2, items from conv_a leaked into conv_b's listing."
    )
    texts_b = [item.data.content[0]["text"] for item in page_b.data]
    assert texts_b == ["bravo input", "bravo output"], (
        f"Expected bravo items only in conv_b, got {texts_b}. "
        "If alpha items appear, the conversation_id filter is broken."
    )
    for item in page_b.data:
        assert item.response_id == "task_b", (
            f"Item {item.id} in conv_b has response_id {item.response_id!r}, expected 'task_b'."
        )

    # Cross-check: item IDs must be disjoint.
    ids_a = {item.id for item in page_a.data}
    ids_b = {item.id for item in page_b.data}
    assert ids_a.isdisjoint(ids_b), (
        f"Item IDs overlap between conversations: "
        f"{ids_a & ids_b}. Each conversation must have "
        "unique item IDs."
    )


# ── updated_at ─────────────────────────────────────────


def test_create_sets_updated_at_equal_to_created_at(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A newly created conversation has updated_at == created_at.
    """
    conv = conversation_store.create_conversation()
    assert conv.updated_at == conv.created_at, (
        f"Expected updated_at ({conv.updated_at}) to equal "
        f"created_at ({conv.created_at}) on a brand-new conversation."
    )


def test_append_bumps_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Appending items to a conversation advances updated_at
    to the current time.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    # Freeze time at creation
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation()
    assert conv.updated_at == 1000

    # Advance time, then append
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 2000)
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_bump",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hi"}],
                ),
            ),
        ],
    )
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.updated_at == 2000, (
        f"Expected updated_at to advance to 2000 after append, got {fetched.updated_at}."
    )


def _deleted_terminal_event(conversation_id: str) -> NewConversationItem:
    return NewConversationItem(
        type="resource_event",
        response_id=conversation_id,
        data=ResourceEventData(
            event_type="session.resource.deleted",
            resource_id="terminal_codex_main",
            resource_type="terminal",
        ),
    )


def test_resource_event_only_append_preserves_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operational resource cleanup must not look like new conversation activity."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation()
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 2000)

    appended = conversation_store.append(conv.id, [_deleted_terminal_event(conv.id)])

    assert [item.type for item in appended] == ["resource_event"]
    assert [item.type for item in conversation_store.list_items(conv.id).data] == [
        "resource_event"
    ]
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.updated_at == 1000


def test_mixed_resource_and_message_append_bumps_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mixed batch remains real activity when it contains a new message."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation()
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 2000)
    message = NewConversationItem(
        type="message",
        response_id="resp_mixed",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
    )

    conversation_store.append(conv.id, [_deleted_terminal_event(conv.id), message])

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.updated_at == 2000


def test_resource_event_with_duplicate_message_preserves_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resource event plus a deduplicated message contains no new activity."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation()
    message = NewConversationItem(
        type="message",
        response_id="resp_duplicate",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
        stable_id="ab" * 16,
    )
    conversation_store.append(conv.id, [message])
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 2000)

    appended = conversation_store.append(conv.id, [message, _deleted_terminal_event(conv.id)])

    assert appended[0].deduplicated is True
    assert [item.type for item in appended] == ["message", "resource_event"]
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.updated_at == 1000


def test_update_title_bumps_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Updating the title of a conversation advances updated_at.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation()
    assert conv.updated_at == 1000

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 3000)
    updated = conversation_store.update_conversation(conv.id, title="New title")
    assert updated is not None
    assert updated.updated_at == 3000, (
        f"Expected updated_at to advance to 3000 after title update, got {updated.updated_at}."
    )


@pytest.mark.parametrize(
    "rebind",
    ["replace_runner_id", "clear_runner_id", "clear_host_binding", "set_host_id"],
)
def test_runner_host_rebind_does_not_bump_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    rebind: str,
) -> None:
    """
    Runner/host binding is live state, so it must leave updated_at alone.

    The sidebar lights its unread dot when ``updated_at`` exceeds the viewer's
    last-seen baseline, so a rebind that stamped ``now`` would flag a
    long-quiet conversation as unread with nothing new to read.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    host_id = "292dfcdf8a31f1319b469f4fa179ac6b"
    _register_host(db_uri, host_id)
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation(
        workspace="/Users/corey/projects/myapp",
    )
    assert conv.updated_at == 1000

    # Three days later, with no new conversation content at all.
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000 + 3 * 86_400)
    if rebind == "replace_runner_id":
        conversation_store.replace_runner_id(conv.id, "runner_abc123")
    elif rebind == "clear_runner_id":
        conversation_store.clear_runner_id(conv.id)
    elif rebind == "clear_host_binding":
        conversation_store.clear_host_binding(conv.id)
    else:
        conversation_store.set_host_id(conv.id, host_id)

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.updated_at == 1000, (
        f"{rebind} bumped updated_at to {fetched.updated_at} with no new "
        "content; that lights the sidebar unread dot on a quiet conversation."
    )


# ── sort_by=updated_at ────────────────────────────────


def test_list_conversations_sort_by_updated_at(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Sorting by updated_at returns conversations in order of
    last activity, not creation order.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    # Create conv_a at t=100, conv_b at t=200
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 100)
    conv_a = conversation_store.create_conversation()
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 200)
    conv_b = conversation_store.create_conversation()

    # Append to conv_a at t=300, making it the most recently updated
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 300)
    conversation_store.append(
        conv_a.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_sort",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hello"}],
                ),
            ),
        ],
    )

    # sort_by=created_at desc → conv_b first (created later)
    by_created = conversation_store.list_conversations(
        sort_by="created_at",
        order="desc",
        kind=None,
    )
    assert by_created.data[0].id == conv_b.id, (
        "Expected bfcc6c068875253adf2f20bf30a19015 first when sorting by created_at desc."
    )

    # sort_by=updated_at desc → conv_a first (updated more recently)
    by_updated = conversation_store.list_conversations(
        sort_by="updated_at",
        order="desc",
        kind=None,
    )
    assert by_updated.data[0].id == conv_a.id, (
        "Expected 94c349190e241f85a984b3df8f129696 first when sorting by updated_at desc, "
        "because it was updated at t=300 vs bfcc6c068875253adf2f20bf30a19015 at t=200."
    )


def test_list_conversations_sort_by_updated_at_with_pagination(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Cursor-based pagination works correctly when sorting
    by updated_at.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    # Create 3 conversations with distinct updated_at values
    ids = []
    for t in (100, 200, 300):
        monkeypatch.setattr(store_mod, "now_epoch", lambda _t=t: _t)
        conv = conversation_store.create_conversation()
        ids.append(conv.id)

    # Reverse the update order: bump the oldest conversation last
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 400)
    conversation_store.append(
        ids[0],
        [
            NewConversationItem(
                type="message",
                response_id="resp_pg",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "pg"}],
                ),
            ),
        ],
    )

    # sort_by=updated_at desc: ids[0] (400), ids[2] (300), ids[1] (200)
    page1 = conversation_store.list_conversations(
        limit=2,
        sort_by="updated_at",
        order="desc",
        kind=None,
    )
    # 2 results with has_more=True
    assert len(page1.data) == 2
    assert page1.has_more is True
    assert page1.data[0].id == ids[0]
    assert page1.data[1].id == ids[2]

    page2 = conversation_store.list_conversations(
        limit=2,
        sort_by="updated_at",
        order="desc",
        after=page1.last_id,
        kind=None,
    )
    # 1 result remaining
    assert len(page2.data) == 1
    assert page2.has_more is False
    assert page2.data[0].id == ids[1]


# ─── Phase 4: parent_conversation_id + name uniqueness ──────


def test_create_conversation_with_parent_pointer_and_title(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Setting ``parent_conversation_id`` + ``title`` round-trips through the row."""
    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent",
        title="coder:auth",
        parent_conversation_id=parent.id,
    )
    # Both fields surface on the entity — proves the row was
    # populated AND the converter pulls the column. Without the
    # converter update, parent_conversation_id would always be
    # None on the returned entity even after the row stores it.
    fetched = conversation_store.get_conversation(child.id)
    assert fetched is not None
    assert fetched.title == "coder:auth"
    assert fetched.parent_conversation_id == parent.id
    assert fetched.kind == "sub_agent"


def test_create_duplicate_title_under_same_parent_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The app-level ``(parent, title)`` check rejects sibling duplicates."""
    from omnigent.stores.conversation_store import NameAlreadyExistsError

    parent = conversation_store.create_conversation()
    conversation_store.create_conversation(
        kind="sub_agent",
        title="coder:auth",
        parent_conversation_id=parent.id,
    )
    # There is no DB unique constraint: create_conversation seeks this parent's
    # children and raises NameAlreadyExistsError when the title is already taken,
    # so a duplicate sub-agent name surfaces cleanly instead of creating a
    # second ambiguous row.
    with pytest.raises(NameAlreadyExistsError):
        conversation_store.create_conversation(
            kind="sub_agent",
            title="coder:auth",
            parent_conversation_id=parent.id,
        )


def test_create_same_title_under_different_parents_succeeds(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Uniqueness is per-parent — ``(p1, "auth")`` and ``(p2, "auth")`` coexist."""
    p1 = conversation_store.create_conversation()
    p2 = conversation_store.create_conversation()
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:auth", parent_conversation_id=p1.id
    )
    # Same title, different parent — no conflict.
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:auth", parent_conversation_id=p2.id
    )
    # Both children must exist; the app-level check scopes to a single parent,
    # so a same-title child under a different parent is never a collision.
    p1_children = conversation_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=p1.id,
    )
    p2_children = conversation_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=p2.id,
    )
    assert len(p1_children.data) == 1
    assert len(p2_children.data) == 1
    assert p1_children.data[0].title == "coder:auth"
    assert p2_children.data[0].title == "coder:auth"


def test_create_null_parent_allows_duplicate_titles(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Top-level conversations (NULL parent) are NOT subject to the uniqueness check."""
    # Both conversations share title="" and parent=None. The app-level check in
    # create_conversation only runs when parent_conversation_id is set, so
    # top-level rows may share a title freely.
    a = conversation_store.create_conversation()
    b = conversation_store.create_conversation()
    assert a.id != b.id
    assert a.parent_conversation_id is None
    assert b.parent_conversation_id is None


def test_list_conversations_filtered_by_parent_returns_children_only(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``parent_conversation_id`` filter scopes results to one parent's sub-tree."""
    parent_a = conversation_store.create_conversation()
    parent_b = conversation_store.create_conversation()
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:auth", parent_conversation_id=parent_a.id
    )
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:payments", parent_conversation_id=parent_a.id
    )
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:other", parent_conversation_id=parent_b.id
    )

    page = conversation_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=parent_a.id,
    )
    # Exactly 2 children for parent_a — proves the WHERE clause
    # excludes parent_b's child. If the filter were a no-op,
    # all 3 sub-agent rows would appear.
    titles = sorted(c.title for c in page.data if c.title)
    assert titles == ["coder:auth", "coder:payments"]


def test_list_conversations_filtered_by_title(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``title`` filter returns only children with an exact title match."""
    parent = conversation_store.create_conversation()
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:auth", parent_conversation_id=parent.id
    )
    conversation_store.create_conversation(
        kind="sub_agent", title="coder:payments", parent_conversation_id=parent.id
    )

    page = conversation_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        title="coder:auth",
    )
    assert len(page.data) == 1
    assert page.data[0].title == "coder:auth"

    empty = conversation_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        title="coder:nonexistent",
    )
    assert len(empty.data) == 0


def test_list_child_conversation_ids_by_parent_groups_direct_subagents(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``list_child_conversation_ids_by_parent`` groups direct sub-agent children.

    The sessions list uses this helper to roll child runner status onto
    parent rows without issuing one ``child_sessions`` query per sidebar
    row. This test proves the helper returns every requested parent key,
    excludes other parents, and does not widen from direct children to
    nested descendants. A conversation is a sub-agent iff it has a parent
    (``kind`` is derived from parent-nullness), so every parented row here
    is a direct child of its parent.
    """
    parent_a = conversation_store.create_conversation()
    parent_b = conversation_store.create_conversation()
    child_a1 = conversation_store.create_conversation(
        kind="sub_agent", title="coder:auth", parent_conversation_id=parent_a.id
    )
    child_a2 = conversation_store.create_conversation(
        kind="sub_agent", title="coder:payments", parent_conversation_id=parent_a.id
    )
    child_b = conversation_store.create_conversation(
        kind="sub_agent", title="coder:other", parent_conversation_id=parent_b.id
    )
    nested = conversation_store.create_conversation(
        kind="sub_agent", title="reviewer:nested", parent_conversation_id=child_a1.id
    )

    result = conversation_store.list_child_conversation_ids_by_parent(
        [parent_a.id, parent_b.id, "5eca720dc2bc6cdc3a99028d7bd0f917", parent_a.id]
    )

    assert set(result) == {parent_a.id, parent_b.id, "5eca720dc2bc6cdc3a99028d7bd0f917"}
    assert len(result[parent_a.id]) == 2
    assert sorted(result[parent_a.id]) == sorted([child_a1.id, child_a2.id])
    assert result[parent_b.id] == [child_b.id]
    assert result["5eca720dc2bc6cdc3a99028d7bd0f917"] == []
    # A grandchild is a direct child of child_a1, not of parent_a — the helper
    # groups by the immediate parent and does not widen to nested descendants.
    assert nested.id not in result[parent_a.id]
    nested_result = conversation_store.list_child_conversation_ids_by_parent([child_a1.id])
    assert nested_result[child_a1.id] == [nested.id]

    pages: list[tuple[str, int]] = []
    while True:
        cursor = (pages[-1][1], pages[-1][0]) if pages else None
        page = conversation_store.list_child_conversation_ids_page(
            parent_a.id, after=cursor, limit=1
        )
        if not page:
            break
        pages.extend(page)
    assert pages == sorted(
        [(child_a1.id, child_a1.created_at), (child_a2.id, child_a2.created_at)],
        key=lambda row: (row[1], row[0]),
        reverse=True,
    )
    assert conversation_store.list_child_conversation_ids_page(parent_b.id) == [
        (child_b.id, child_b.created_at)
    ]
    assert conversation_store.list_child_conversation_ids_page(child_a1.id) == [
        (nested.id, nested.created_at)
    ]


def test_bounded_list_child_conversation_ids_by_parent_pages_and_chunks(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Bounded child lookup uses UNION ALL equality seeks and keyset pagination on index order."""
    from omnigent.db.db_models import SqlConversation, workspace_scope
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    parents = [conversation_store.create_conversation() for _ in range(9)]
    # Varied child counts: 0, 1, 4 (exact page), 11 (multi-page tail with timestamp ties), etc.
    counts = [0, 1, 4, 11, 0, 5, 2, 0, 7]
    children_rows: list[SqlConversation] = []
    expected_by_parent: dict[str, list[tuple[int, str]]] = {p.id: [] for p in parents}
    for p_idx, (parent, child_count) in enumerate(zip(parents, counts, strict=True)):
        for c_idx in range(child_count):
            cid = uuid.uuid4().hex
            # Force timestamp ties across page boundaries on the heavy parent.
            stamp = 1_700_000_000 + (c_idx // 3 if p_idx == 3 else c_idx)
            expected_by_parent[parent.id].append((stamp, cid))
            children_rows.append(
                SqlConversation(
                    workspace_id=0,
                    id=cid,
                    root_conversation_id=parent.id,
                    parent_conversation_id=parent.id,
                    created_at=stamp,
                    updated_at=stamp,
                    title="",
                    next_position=0,
                    archived=False,
                )
            )
    # Grandchild and another workspace's child under same parent id must never leak.
    grandchild_parent = children_rows[0].id
    children_rows.append(
        SqlConversation(
            workspace_id=0,
            id=uuid.uuid4().hex,
            root_conversation_id=parents[1].id,
            parent_conversation_id=grandchild_parent,
            created_at=1_700_000_500,
            updated_at=1_700_000_500,
            title="",
            next_position=0,
            archived=False,
        )
    )
    with Session(conversation_store._conv_engine) as sess, sess.begin():
        sess.add_all(children_rows)
    with workspace_scope(7):
        other_ws_parent = conversation_store.create_conversation()
        conversation_store.create_conversation(
            kind="sub_agent", parent_conversation_id=other_ws_parent.id
        )

    # Production defaults must stay within the 10,001-row bound and D1's 100-bind limit.
    assert (
        store_mod._CHILD_IDS_UNION_PARENTS * store_mod._CHILD_IDS_MAX_ROWS_PER_STATEMENT <= 10_001
    )
    assert store_mod._CHILD_IDS_UNION_PARENTS * 4 <= store_mod._D1_MAX_BOUND_PARAMETERS

    monkeypatch.setattr(store_mod, "_CHILD_IDS_UNION_PARENTS", 4)
    monkeypatch.setattr(store_mod, "_CHILD_IDS_MAX_ROWS_PER_STATEMENT", 4)

    missing_id = uuid.uuid4().hex
    query_ids = [p.id for p in parents] + [missing_id, parents[3].id, other_ws_parent.id]
    dialect_name = conversation_store._conv_engine.dialect.name

    def _extract_limits(sql: str, params: Any) -> list[int]:
        if isinstance(params, dict):
            return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
        values: list[int] = []
        for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
            if match.group(1) is not None:
                values.append(int(match.group(1)))
            elif match.group(2) is not None:
                values.append(int(params[sql[: match.start()].count("?")]))
            else:
                values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
        return values

    @contextmanager
    def _capture_sql_with_params() -> Iterator[list[tuple[str, Any]]]:
        captured: list[tuple[str, Any]] = []

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            captured.append((stmt, params))

        event.listen(conversation_store._conv_engine, "before_cursor_execute", _on_exec)
        try:
            yield captured
        finally:
            event.remove(conversation_store._conv_engine, "before_cursor_execute", _on_exec)

    from omnigent.db.utils import shared_read_scope

    with serving_features(set()) as active:
        with _capture_sql_with_params() as off_stmts:
            off_result = conversation_store.list_child_conversation_ids_by_parent(query_ids)

        active.add(Feature.BOUNDED_STORE_READS)
        txn_events: list[str] = []

        def _on_begin(_conn: Any) -> None:
            txn_events.append("begin")

        def _on_end(_conn: Any) -> None:
            txn_events.append("end")

        # Exercise inside an active shared_read_scope() (matching routes_core._read_page) and
        # observe real DB transaction boundaries rather than counting session-factory calls.
        with shared_read_scope():
            # Warm the ambient shared-read transaction first so any reuse or concurrent
            # checkout is directly visible in the event sequence.
            assert conversation_store.get_conversation(parents[0].id) is not None
            event.listen(conversation_store._conv_engine, "begin", _on_begin)
            event.listen(conversation_store._conv_engine, "rollback", _on_end)
            event.listen(conversation_store._conv_engine, "commit", _on_end)
            try:
                with _capture_sql_with_params() as on_stmts:
                    on_result = conversation_store.list_child_conversation_ids_by_parent(query_ids)
            finally:
                event.remove(conversation_store._conv_engine, "begin", _on_begin)
                event.remove(conversation_store._conv_engine, "rollback", _on_end)
                event.remove(conversation_store._conv_engine, "commit", _on_end)
            # Subsequent reads in the same shared_read_scope() lazily reopen a shared session.
            assert conversation_store.get_conversation(parents[0].id) is not None

        expected_ordered = {
            pid: [cid for _, cid in sorted(entries, reverse=True)]
            for pid, entries in expected_by_parent.items()
        }
        expected_ordered[missing_id] = []
        expected_ordered[other_ws_parent.id] = []
        assert on_result == expected_ordered
        assert list(on_result) == list(dict.fromkeys(query_ids))
        assert [len(on_result[p.id]) for p in parents] == counts
        if dialect_name != "sqlite":
            assert on_result == off_result
        else:
            # On SQLite, legacy ties on rowid while bounded aligns with
            # list_child_conversation_ids_page on (created_at DESC, id DESC).
            for pid in expected_ordered:
                assert sorted(on_result[pid]) == sorted(off_result[pid])

        # Ambient shared checkout ends first, then 3 first-page batches + 5 continuation tails
        # each run in their own strictly sequential transaction (never two concurrent checkouts).
        assert txn_events == ["end"] + ["begin", "end"] * 8

        # Multiple equivalent spellings of one heavy parent (11 children crossing continuation
        # boundaries) must deduplicate into one SQL branch with no duplicate children.
        heavy_id = parents[3].id
        alias_keys = [str(uuid.UUID(heavy_id)), heavy_id, f"conv_{heavy_id}"]
        with _capture_sql_with_params() as alias_stmts:
            alias_res = conversation_store.list_child_conversation_ids_by_parent(alias_keys)
        assert list(alias_res) == alias_keys
        for key in alias_keys:
            assert alias_res[key] == expected_ordered[heavy_id]
        alias_selects = [s for s, _ in alias_stmts if "FROM conversations" in s]
        # 1 single-parent first page + 2 continuation pages (4 + 4 + 3 = 11), zero UNION ALL.
        assert len(alias_selects) == 3
        assert not any("UNION ALL" in s for s in alias_selects)

        # Prove supplied-session reuse across BOTH first page and continuation via >4 uncommitted
        # children visible only inside ap_sess, then roll back and confirm none persisted.
        uncommitted_entries = [(1_700_000_990 + idx, uuid.uuid4().hex) for idx in range(5)]
        with Session(conversation_store._conv_engine) as supplied_sess:
            supplied_sess.add_all(
                [
                    SqlConversation(
                        workspace_id=0,
                        id=cid,
                        root_conversation_id=parents[0].id,
                        parent_conversation_id=parents[0].id,
                        created_at=stamp,
                        updated_at=stamp,
                        title="",
                        next_position=0,
                        archived=False,
                    )
                    for stamp, cid in uncommitted_entries
                ]
            )
            supplied_sess.flush()
            in_tx = conversation_store._child_conversation_ids_by_parent(
                supplied_sess, [parents[0].id]
            )
            assert in_tx[parents[0].id] == [
                cid for _, cid in sorted(uncommitted_entries, reverse=True)
            ]
            supplied_sess.rollback()
        assert conversation_store.list_child_conversation_ids_by_parent([parents[0].id]) == {
            parents[0].id: []
        }

        # Cascade deletion via canonical, dashed, and legacy conv_-prefixed root IDs must delete
        # the entire subtree (root, child, and grandchild) without leaving descendants orphaned.
        assert asyncio.run(conversation_store.delete_conversation(parents[1].id)) is True
        assert conversation_store.get_conversation(grandchild_parent) is None
        for fmt in (lambda cid: str(uuid.UUID(cid)), lambda cid: f"conv_{cid}"):
            sub_root = conversation_store.create_conversation()
            sub_child = conversation_store.create_conversation(
                kind="sub_agent", parent_conversation_id=sub_root.id
            )
            sub_grand = conversation_store.create_conversation(
                kind="sub_agent", parent_conversation_id=sub_child.id
            )
            assert asyncio.run(conversation_store.delete_conversation(fmt(sub_root.id))) is True
            assert conversation_store.get_conversation(sub_root.id) is None
            assert conversation_store.get_conversation(sub_child.id) is None
            assert conversation_store.get_conversation(sub_grand.id) is None

        # Cover Cloudflare D1 dialect path on SQLite across multiple parents + continuation.
        if dialect_name == "sqlite":
            with monkeypatch.context() as d1_mp:
                d1_mp.setattr(conversation_store._conv_engine.dialect, "name", "cloudflare_d1")
                with _capture_sql_with_params() as d1_stmts:
                    d1_res = conversation_store.list_child_conversation_ids_by_parent(
                        [parents[2].id, parents[3].id, parents[5].id]
                    )
            assert d1_res[parents[2].id] == expected_ordered[parents[2].id]
            assert d1_res[parents[3].id] == expected_ordered[parents[3].id]
            assert d1_res[parents[5].id] == expected_ordered[parents[5].id]
            d1_selects = [(s, p) for s, p in d1_stmts if "FROM conversations" in s]
            assert any("UNION ALL" in s for s, _ in d1_selects)
            assert all(len(p) <= store_mod._D1_MAX_BOUND_PARAMETERS for _, p in d1_selects)

        # Finite-pool regression: pool_size=1, max_overflow=0 inside a warmed shared_read_scope()
        # must complete pagination without pool TimeoutError and allow subsequent scoped reads.
        from sqlalchemy import create_engine as sa_create_engine
        from sqlalchemy.pool import QueuePool

        from omnigent.db.utils import make_named_managed_session_maker

        finite_db = tmp_path / "finite_pool.db"
        finite_store = SqlAlchemyConversationStore(f"sqlite:///{finite_db}")
        finite_engine = sa_create_engine(
            f"sqlite:///{finite_db}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1,
        )
        try:
            finite_store._engine = finite_engine
            finite_store._conv_engine = finite_engine
            finite_store._session = make_named_managed_session_maker(
                finite_engine, query_name_prefix="omnigent.conversation_store"
            )
            finite_store._conv_session = make_named_managed_session_maker(
                finite_engine, query_name_prefix="omnigent.conversation_store"
            )
            finite_store._conv_unshared_session = make_named_managed_session_maker(
                finite_engine,
                query_name_prefix="omnigent.conversation_store",
                reuse_shared_reads=False,
            )
            finite_store._conv_session_immediate = make_named_managed_session_maker(
                finite_engine, query_name_prefix="omnigent.conversation_store", immediate=True
            )
            fp = finite_store.create_conversation()
            f_children = [
                finite_store.create_conversation(kind="sub_agent", parent_conversation_id=fp.id)
                for _ in range(6)
            ]
            with shared_read_scope():
                assert finite_store.get_conversation(fp.id) is not None
                f_res = finite_store.list_child_conversation_ids_by_parent([fp.id])
                assert sorted(f_res[fp.id]) == sorted(c.id for c in f_children)
                assert finite_store.get_conversation(fp.id) is not None
        finally:
            finite_engine.dispose()

    off_selects = [s for s, _ in off_stmts if "FROM conversations" in s]
    assert len(off_selects) == 1 and "LIMIT" not in off_selects[0]

    on_selects = [(s, p) for s, p in on_stmts if "FROM conversations" in s]
    # 3 UNION ALL first-page batches + 5 continuation tails = 8 bounded statements on all dialects.
    assert len(on_selects) == 8
    union_stmts = [s for s, _ in on_selects if "UNION ALL" in s]
    assert len(union_stmts) == 3
    assert all(s.count("UNION ALL") + 1 <= 4 for s in union_stmts)
    for stmt, params in on_selects:
        assert "parent_conversation_id IN" not in stmt
        assert "rowid" not in stmt.lower()
        assert "ORDER BY conversations.created_at DESC, conversations.id DESC" in stmt
        limits = _extract_limits(stmt, params)
        assert limits and all(1 <= val <= 4 for val in limits)
        assert sum(limits) <= 4 * 4
        if dialect_name == "mysql":
            assert "FORCE INDEX (idx_conversations_parent)" in stmt

    if dialect_name == "sqlite":
        with conversation_store._conv_engine.connect() as conn:
            for stmt, params in on_selects:
                plan = "\n".join(
                    str(row[-1])
                    for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + stmt, params).all()
                )
                assert "idx_conversations_parent" in plan, plan
                assert "TEMP B-TREE" not in plan.upper(), plan


def test_project_conversation_id_pages_keep_scope_and_resume_removed_members(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    from omnigent.db.db_models import workspace_scope

    project = uuid.uuid4().hex
    root = conversation_store.create_conversation(project_id=project)
    child = conversation_store.create_conversation(
        project_id=project, kind="sub_agent", parent_conversation_id=root.id
    )
    side = conversation_store.create_conversation(
        project_id=project,
        kind="sub_agent",
        parent_conversation_id=root.id,
        side_chat_parent_id=root.id,
    )
    conversation_store.update_conversation(child.id, archived=True)
    conversation_store.create_conversation(project_id=uuid.uuid4().hex)
    with workspace_scope(424242):
        foreign = conversation_store.create_conversation(project_id=project)
    expected = sorted([root.id, child.id, side.id])
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        queries.append((statement, parameters))

    event.listen(conversation_store._engine, "before_cursor_execute", capture)
    try:
        for limit in (0, -1):
            with pytest.raises(ValueError, match="limit must be positive"):
                conversation_store.list_project_conversation_ids_page(project, limit=limit)
        assert queries == []
        assert (
            conversation_store.list_project_conversation_ids_page(project, limit=1) == expected[:1]
        )
        assert (
            conversation_store.list_project_conversation_ids_page(
                project, after=expected[0], include_after=True, limit=1
            )
            == expected[:1]
        )
        assert (
            conversation_store.list_project_conversation_ids_page(
                project, after=expected[0], limit=2
            )
            == expected[1:]
        )
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", capture)
    queries = [
        (sql, params) for sql, params in queries if sql.lstrip().upper().startswith("SELECT")
    ]
    assert len(queries) == 3
    assert all("conversation_metadata" in sql and "LIMIT" in sql for sql, _ in queries)
    if conversation_store._engine.dialect.name == "sqlite":
        with conversation_store._engine.connect() as connection:
            plans = [
                str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters).all())
                for sql, parameters in queries
            ]
        for plan in plans:
            assert "SEARCH" in plan and "ix_conversation_metadata_project_id" in plan, plan
            assert "TEMP B-TREE" not in plan, plan
            assert "workspace_id=? AND project_id=?" in plan, plan
        for plan in plans[1:]:
            assert "id>?" in "".join(plan.split()), plan
    assert conversation_store.set_conversation_project(expected[0], None)
    assert (
        conversation_store.list_project_conversation_ids_page(
            project, after=expected[0], include_after=True, limit=2
        )
        == expected[1:]
    )
    with workspace_scope(424242):
        assert conversation_store.list_project_conversation_ids_page(project) == [foreign.id]


def test_child_conversation_page_uses_parent_index_for_first_and_next_page(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    if conversation_store._engine.dialect.name != "sqlite":
        pytest.skip("SQLite query-plan assertion")
    parent = conversation_store.create_conversation()
    children = [
        conversation_store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
        for _ in range(3)
    ]
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(conversation_store._engine, "before_cursor_execute", capture)
    try:
        first = conversation_store.list_child_conversation_ids_page(parent.id, limit=1)
        following = conversation_store.list_child_conversation_ids_page(
            parent.id, after=(first[0][1], first[0][0]), limit=1
        )
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", capture)
    assert len(first) == len(following) == 1
    assert {first[0][0], following[0][0]} <= {child.id for child in children}
    assert len(queries) == 2
    with conversation_store._engine.connect() as conn:
        plans = [
            str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all())
            for statement, parameters in queries
        ]
    for plan in plans:
        assert "idx_conversations_parent" in plan, plan
        assert "TEMP B-TREE" not in plan, plan
    assert "(created_at,id)<(?,?)" in "".join(plans[1].split()), plans[1]


# ── agent_id filter on list_conversations ──────────────


def test_list_conversations_filtered_by_agent_id_returns_matching_only(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """
    Powers Omnigent mode ``--continue`` (resume the most-recent
    conversation for *this agent*). Two agents, three
    conversations: agent_alpha owns convs 1+2, agent_beta
    owns conv 3. Filtering by agent_alpha returns exactly the
    two conversations agent_alpha touched.

    The filter uses ``conversations.agent_id`` directly
    (the tasks table has been removed).

    What breaks if this fails: ``--continue`` either resumes a
    conversation belonging to the wrong agent (privacy /
    correctness regression) or returns nothing when prior
    history exists.

    :param conversation_store: The conversation store fixture.
    :param agent_store: The agent store fixture.
    """
    alpha = agent_store.create(
        agent_id="f1e73205d3a559f97d5e9021d95832d2",
        name="alpha",
        bundle_location="f1e73205d3a559f97d5e9021d95832d2/h",
    )
    beta = agent_store.create(
        agent_id="c796e62af763f9d951301fead40d20de",
        name="beta",
        bundle_location="c796e62af763f9d951301fead40d20de/h",
    )
    conv1 = conversation_store.create_conversation(agent_id=alpha.id)
    conv2 = conversation_store.create_conversation(agent_id=alpha.id)
    conv3 = conversation_store.create_conversation(agent_id=beta.id)
    _ = conv3  # ensure conv3 exists but is not returned

    page = conversation_store.list_conversations(agent_id=alpha.id)
    returned_ids = {c.id for c in page.data}
    # Exactly two conversations, both owned by alpha — beta's
    # conversation must be excluded.
    assert returned_ids == {conv1.id, conv2.id}


def test_list_conversations_agent_name_holds_one_connection_at_a_time(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
    db_uri: str,
) -> None:
    """
    Filtering by agent name must not hold two pooled connections at once,
    which can exhaust the pool under concurrency.

    :param conversation_store: The conversation store fixture.
    :param agent_store: The agent store fixture.
    :param db_uri: The shared single-DB URI behind both stores.
    """
    gamma = agent_store.create(
        agent_id="3c1f0e9b2a7d4c6e8f0a1b2c3d4e5f60",
        name="gamma",
        bundle_location="3c1f0e9b2a7d4c6e8f0a1b2c3d4e5f60/h",
    )
    conv = conversation_store.create_conversation(agent_id=gamma.id)
    conversation_store.create_conversation()
    engine = get_or_create_engine(db_uri)
    peak_checked_out: list[int] = []

    def _on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        peak_checked_out.append(engine.pool.checkedout())

    event.listen(engine, "checkout", _on_checkout)
    try:
        page = conversation_store.list_conversations(agent_name="gamma")
    finally:
        event.remove(engine, "checkout", _on_checkout)

    assert {c.id for c in page.data} == {conv.id}
    assert peak_checked_out, "the listing must check out a connection"
    assert max(peak_checked_out) == 1


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
def test_list_conversations_pages_same_name_agents_in_workspace(
    request: pytest.FixtureRequest, store_fixture: str
) -> None:
    from omnigent.db.db_models import workspace_scope

    store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)

    def create(name: str, agent_id: str) -> Conversation:
        return store.create_session_with_agent(
            agent_id=agent_id,
            agent_name=name,
            agent_bundle_location="bundle",
            agent_description=None,
        ).conversation

    copies = [create("worker", uuid.uuid4().hex) for _ in range(2)]
    other_id = uuid.uuid4().hex
    create("other", other_id)
    with workspace_scope(17):
        create("worker", other_id)

    with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
        first = store.list_conversations(agent_name="worker", limit=1)
    second = store.list_conversations(agent_name="worker", limit=1, after=first.last_id)
    assert first.has_more and not second.has_more
    assert {c.id for c in first.data + second.data} == {c.id for c in copies}
    assert not store.list_conversations(agent_name="missing").data

    # A shared database should not send every same-named agent id to the client.
    reads = [s for s in statements if re.search(r"\b(?:agents|conversations)\b", s)]
    assert len(reads) == (1 if store._engine is store._conv_engine else 2), reads


def test_list_conversations_agent_id_none_disables_filter(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """
    The default (``agent_id=None``) returns every conversation,
    including ones without an agent binding. Pinning this so the filter
    stays opt-in and existing callers (the ``/switch`` slash
    command, list endpoint without filter) keep their
    cross-agent visibility.

    :param conversation_store: The conversation store fixture.
    :param agent_store: The agent store fixture.
    """
    alpha = agent_store.create(
        agent_id="1b8cb3bf470399f2dab62adfc4e0a47e",
        name="alpha2",
        bundle_location="1b8cb3bf470399f2dab62adfc4e0a47e/h",
    )
    conv_with_agent = conversation_store.create_conversation(agent_id=alpha.id)
    conv_without_agent = conversation_store.create_conversation()

    page = conversation_store.list_conversations()
    returned_ids = {c.id for c in page.data}
    # Both conversations present — no agent_id filter applied.
    assert conv_with_agent.id in returned_ids
    assert conv_without_agent.id in returned_ids


def test_list_conversations_filter_distinct_by_agent_id(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """
    A conversation bound to an agent appears exactly once in the
    result when filtered by that agent's id.

    The filter now uses ``conversations.agent_id`` directly
    (the tasks table has been removed) — each conversation
    appears at most once by definition.

    :param conversation_store: The conversation store fixture.
    :param agent_store: The agent store fixture.
    """
    alpha = agent_store.create(
        agent_id="088b0cf9ba41af7589984807d30c5789",
        name="alpha3",
        bundle_location="088b0cf9ba41af7589984807d30c5789/h",
    )
    conv = conversation_store.create_conversation(agent_id=alpha.id)

    page = conversation_store.list_conversations(agent_id=alpha.id)
    assert [c.id for c in page.data] == [conv.id]


def test_list_conversations_filter_orders_by_sort_by(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With ``agent_id`` AND ``sort_by="updated_at"``, the result
    is ordered by the conversation's updated_at. This is what
    ``--continue`` relies on: "the conversation I most recently
    *did anything in*", which is reflected in the conversation's
    own ``updated_at`` (bumped on every append).

    The filter uses ``conversations.agent_id`` directly
    (the tasks table has been removed).

    :param conversation_store: The conversation store fixture.
    :param agent_store: The agent store fixture.
    :param monkeypatch: Pytest monkeypatch for time control.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    alpha = agent_store.create(
        agent_id="56d6facd8237c8523d783d591fa43baa",
        name="alpha4",
        bundle_location="56d6facd8237c8523d783d591fa43baa/h",
    )

    # Create two conversations at distinct timestamps so
    # ``updated_at`` differs.
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 100)
    older = conversation_store.create_conversation(agent_id=alpha.id)
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 200)
    newer = conversation_store.create_conversation(agent_id=alpha.id)
    _ = newer  # both created; newer has later created_at

    # Bump older's updated_at so it becomes the most recently updated.
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 300)
    conversation_store.append(
        older.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_recency",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "bump"}],
                ),
            ),
        ],
    )

    page = conversation_store.list_conversations(
        agent_id=alpha.id,
        sort_by="updated_at",
        order="desc",
        limit=1,
    )
    # ``older`` is now the most-recently-updated conversation
    # despite being created earlier.
    assert [c.id for c in page.data] == [older.id]


def test_cascade_delete_removes_descendants(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting a parent removes children + grandchildren without a recursive CTE."""
    import asyncio

    parent = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", title="coder:auth", parent_conversation_id=parent.id
    )
    grandchild = conversation_store.create_conversation(
        kind="sub_agent", title="reviewer:nested", parent_conversation_id=child.id
    )
    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        asyncio.run(conversation_store.delete_conversation(parent.id))
    # MySQL 8.4 fails a recursive CTE whose temporary table is created on disk.
    assert not [statement for statement in statements if "RECURSIVE" in statement.upper()]
    assert conversation_store.get_conversation(parent.id) is None
    assert conversation_store.get_conversation(child.id) is None, (
        "Child not cascaded — FK ondelete=CASCADE missing or migration didn't apply it"
    )
    assert conversation_store.get_conversation(grandchild.id) is None, (
        "Grandchild not cascaded — recursive FK cascade missing"
    )


# ── Runner pinning (designs/RUNNER.md §5) ─────────────


def test_runner_id_default_null(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Fresh conversations have no runner pin until first dispatch claims one."""
    conv = conversation_store.create_conversation()
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    # ``runner_id`` is the load-bearing assertion — proves the column flowed
    # all the way from the DB row to the entity. A non-None default would
    # mean the entity dataclass is masking the SQL NULL.
    assert fetched.runner_id is None


def test_replace_runner_id_allows_internal_non_session_conversation(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Internal sub-agent conversations can inherit runner bindings."""
    conv = conversation_store.create_conversation()

    updated = conversation_store.replace_runner_id(conv.id, "runner-uuid-1")

    assert updated.runner_id == "runner-uuid-1"
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.runner_id == "runner-uuid-1"


@pytest.mark.parametrize("limit", [1, 4])
def test_list_runner_session_statuses_pages(
    conversation_store: SqlAlchemyConversationStore, limit: int
) -> None:
    from omnigent.db.db_models import (
        SqlConversationMetadata,
        current_workspace_id,
        workspace_scope,
    )

    expected = []
    for status in (None, "running", "waiting", "idle", "failed"):
        row = conversation_store.create_conversation(runner_id="runner-target")
        if status is not None:
            conversation_store.set_session_live_status(row.id, status)
        if status == "running":
            conversation_store.update_conversation(row.id, archived=True)
        expected.append((row.id, status))
    unknown = conversation_store.create_conversation(runner_id="runner-target")
    with conversation_store._session_immediate("test_future_live_status") as session:
        meta = session.get(SqlConversationMetadata, (current_workspace_id(), unknown.id))
        assert meta is not None
        meta.live_status = 32767
    expected.append((unknown.id, None))
    conversation_store.create_conversation(runner_id="runner-other")
    conversation_store.create_conversation()
    with workspace_scope(424242):
        conversation_store.create_conversation(runner_id="runner-target")

    actual = []
    after = None
    while True:
        page = conversation_store.list_runner_session_statuses(
            "runner-target", after=after, limit=limit
        )
        assert len(page) <= limit
        actual.extend(page)
        if len(page) < limit:
            break
        assert after is None or page[-1][0] > after
        after = page[-1][0]
    assert actual == sorted(expected)
    for invalid_limit in (0, 1001):
        with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
            conversation_store.list_runner_session_statuses("runner-target", limit=invalid_limit)


@pytest.mark.parametrize("status", [None, "idle", "running", "waiting", "failed"])
def test_settle_intentionally_stopped_session_requires_current_runner(
    conversation_store: SqlAlchemyConversationStore,
    status: str | None,
) -> None:
    from omnigent.db.db_models import workspace_scope

    conv = conversation_store.create_conversation(runner_id="runner-stopped")
    if status is not None:
        conversation_store.set_session_live_status(conv.id, status)
    conversation_store.set_labels(conv.id, {"omnigent.last_task_error_code": "preserved"})
    before = conversation_store.get_conversation(conv.id)
    with workspace_scope(424242):
        assert not conversation_store.settle_intentionally_stopped_session(
            conv.id, "runner-stopped"
        )
    assert not conversation_store.settle_intentionally_stopped_session(conv.id, "runner-other")
    assert conversation_store.get_conversation(conv.id).live_status == status
    settled = conversation_store.settle_intentionally_stopped_session(conv.id, "runner-stopped")
    assert settled is (status != "failed")
    after = conversation_store.get_conversation(conv.id)
    assert after.live_status == ("failed" if status == "failed" else "idle")
    assert after.labels == before.labels
    assert after.updated_at == before.updated_at
    assert not conversation_store.settle_intentionally_stopped_session("0" * 32, "runner-stopped")


def test_intentional_stop_preserves_unknown_live_status(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    conv = conversation_store.create_conversation(runner_id="runner-stopped")
    metadata_key = (current_workspace_id(), conv.id)
    with conversation_store._session_immediate("test_future_live_status") as session:
        meta = session.get(SqlConversationMetadata, metadata_key)
        assert meta is not None
        meta.live_status = 32767

    assert not conversation_store.settle_intentionally_stopped_session(conv.id, "runner-stopped")
    with conversation_store._session("check_future_live_status") as session:
        meta = session.get(SqlConversationMetadata, metadata_key)
        assert meta is not None
        assert meta.live_status == 32767


def test_runner_session_status_page_uses_runner_index(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    if conversation_store._engine.dialect.name != "sqlite":
        pytest.skip("SQLite query-plan assertion")
    rows = [conversation_store.create_conversation(runner_id="runner-target") for _ in range(5)]
    cursor = sorted(row.id for row in rows)[1]
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(conversation_store._engine, "before_cursor_execute", capture)
    try:
        page = conversation_store.list_runner_session_statuses(
            "runner-target", after=cursor, limit=2
        )
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", capture)
    assert len(page) == 2
    assert len(queries) == 1, "Teardown needs only the bounded metadata read"
    statement, parameters = queries[0]
    with conversation_store._engine.connect() as conn:
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
    description = str(plan)
    assert "ix_conversation_metadata_runner_id" in description, description
    # SQLite's textual plan must show a cursor seek, not only use the index:
    # scanning earlier pages through that index would still do unbounded work.
    assert "id>?" in "".join(description.split()), description
    assert "TEMP B-TREE" not in description, description


@pytest.mark.parametrize("host_count", [0, 1, 3])
@pytest.mark.parametrize("sessions_per_host", [4, 250])
def test_runner_host_lookup_is_bounded(
    conversation_store: SqlAlchemyConversationStore, host_count: int, sessions_per_host: int
) -> None:
    from omnigent.db.db_models import workspace_scope

    hosts = [f"{value:032x}" for value in range(1, host_count + 1)]
    for host_id in [None, *hosts]:
        for _ in range(sessions_per_host):
            conv = conversation_store.create_conversation(runner_id="runner-target")
            if host_id is not None:
                conversation_store.set_host_id(conv.id, host_id, "/workspace")
    other = conversation_store.create_conversation(runner_id="runner-other")
    conversation_store.set_host_id(other.id, "f" * 32, "/workspace")
    with workspace_scope(424242):
        other = conversation_store.create_conversation(runner_id="runner-target")
        conversation_store.set_host_id(other.id, "e" * 32, "/workspace")
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(conversation_store._engine, "before_cursor_execute", capture)
    try:
        assert conversation_store.get_runner_host_ids("runner-target") == hosts[:2]
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", capture)
    assert len(queries) == 1, "Host classification must use one statement snapshot"
    assert all("LIMIT" in statement for statement, _ in queries)
    with conversation_store._engine.connect() as connection:
        for statement, parameters in queries:
            assert len(connection.exec_driver_sql(statement, parameters).all()) <= 10_001
            assert "host_id =" not in statement
    if conversation_store._engine.dialect.name == "sqlite":
        with conversation_store._engine.connect() as connection:
            for statement, parameters in queries:
                plan = str(
                    connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
                )
                assert "ix_conversation_metadata_runner_id" in plan, plan
                assert "TEMP B-TREE" not in plan, plan


def test_list_host_ids_for_runner_reads_metadata_only(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db.db_models import workspace_scope
    from omnigent.stores.conversation_store import sqlalchemy_store

    session_ids = sorted(
        conversation_store.create_conversation(runner_id="runner-target").id for _ in range(5)
    )
    # Assign in id order so host "c" sits alone on the last page.
    for session_id, host_id in zip(
        session_ids, ["a" * 32, "a" * 32, None, "b" * 32, "c" * 32], strict=True
    ):
        conversation_store.set_labels(session_id, {"note": "loaded only by full reads"})
        if host_id is not None:
            conversation_store.set_host_id(session_id, host_id, "/workspace")
    other = conversation_store.create_conversation(runner_id="runner-other")
    conversation_store.set_host_id(other.id, "e" * 32, "/workspace")
    with workspace_scope(424242):
        foreign = conversation_store.create_conversation(runner_id="runner-target")
        conversation_store.set_host_id(foreign.id, "d" * 32, "/workspace")
    full_read_host_ids = {
        conv.host_id
        for conv in conversation_store.list_conversations_by_runner_id("runner-target")
        if conv.host_id
    }
    # Five sessions in pages of two, so host "c" is read only on the third page.
    monkeypatch.setattr(sqlalchemy_store, "_RUNNER_HOST_PAGE_SIZE", 2)
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    engines = {conversation_store._engine, conversation_store._conv_engine}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", capture)
    try:
        host_ids = conversation_store.list_host_ids_for_runner("runner-target")
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", capture)
    assert host_ids == full_read_host_ids == {"a" * 32, "b" * 32, "c" * 32}
    assert conversation_store.list_host_ids_for_runner("runner-missing") == set()
    assert len(queries) == 3, queries
    for statement, _ in queries:
        assert "omnigent_conversation_metadata" in statement, statement
        assert "LIMIT" in statement, statement
        assert not re.search(r"\b(conversations|conversation_labels)\b", statement), statement
    if conversation_store._engine.dialect.name == "sqlite":
        with conversation_store._engine.connect() as connection:
            for index, (statement, parameters) in enumerate(queries):
                plan = str(
                    connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
                )
                assert "ix_conversation_metadata_runner_id" in plan, plan
                assert "TEMP B-TREE" not in plan, plan
                # Later pages must seek past the cursor, not rescan earlier pages.
                if index:
                    assert "id>?" in "".join(plan.split()), plan


@pytest.mark.parametrize("row_count", [10_000, 10_001])
def test_runner_host_lookup_fails_closed_at_safety_budget(conversation_store, row_count):
    from sqlalchemy import func, insert, select

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    host_id = "a" * 32
    with conversation_store._session_immediate("seed_runner_lookup_budget") as session:
        session.execute(
            insert(SqlConversationMetadata),
            [
                {
                    "id": f"{index:032x}",
                    "runner_id": "runner-target",
                    "host_id": host_id,
                    "workspace": "/workspace",
                }
                for index in range(row_count)
            ],
        )
    if row_count == 10_000:
        assert conversation_store.get_runner_host_ids("runner-target") == [host_id]
    else:
        with pytest.raises(ValueError, match="safety limit"):
            conversation_store.get_runner_host_ids("runner-target")

    writes = []

    def capture(_conn, cursor, statement, _params, _context, _executemany):
        if statement.lstrip().upper().startswith("UPDATE omnigent_conversation_metadata".upper()):
            writes.append(cursor.rowcount)

    event.listen(conversation_store._engine, "after_cursor_execute", capture)
    try:
        if row_count == 10_000:
            conversation_store.touch_profile_runner_liveness("runner-target", now=123)
        else:
            with pytest.raises(ValueError, match="safety limit"):
                conversation_store.touch_profile_runner_liveness("runner-target", now=123)
    finally:
        event.remove(conversation_store._engine, "after_cursor_execute", capture)
    assert writes == ([10_000] if row_count == 10_000 else [])
    with conversation_store._session("check_bounded_admission_liveness") as session:
        stamped = session.scalar(
            select(func.count())
            .select_from(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.runner_id == "runner-target",
                SqlConversationMetadata.runner_last_seen == 123,
            )
        )
    assert stamped == (10_000 if row_count == 10_000 else 0)


def test_runner_host_lookup_retains_snapshot_during_rotation(conversation_store):
    from sqlalchemy import insert, update

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    host_id = "a" * 32
    replacement_id, source_id = "0" * 32, "f" * 32
    with conversation_store._session_immediate("seed_runner_rotation") as session:
        session.execute(
            insert(SqlConversationMetadata),
            [
                {"id": replacement_id, "runner_id": None, "host_id": None},
                {
                    "id": source_id,
                    "runner_id": "runner-target",
                    "host_id": host_id,
                    "workspace": "/workspace",
                },
                *[
                    {"id": f"{index:032x}", "runner_id": "runner-target", "host_id": None}
                    for index in range(1, 251)
                ],
            ],
        )
    rotated = False

    def rotate(_conn, _cursor, statement, _parameters, _context, _many):
        nonlocal rotated
        if rotated or not (
            statement.lstrip().upper().startswith("SELECT") and "runner_id =" in statement
        ):
            return
        rotated = True
        # Move the only host association behind a keyset cursor while a read is open.
        with conversation_store._engine.begin() as connection:
            for session_id, runner_id, bound_host in (
                (replacement_id, "runner-target", host_id),
                (source_id, None, None),
            ):
                connection.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == session_id,
                    )
                    .values(runner_id=runner_id, host_id=bound_host, workspace="/workspace")
                )

    event.listen(conversation_store._engine, "after_cursor_execute", rotate)
    try:
        assert conversation_store.get_runner_host_ids("runner-target") == [host_id]
        assert rotated
    finally:
        event.remove(conversation_store._engine, "after_cursor_execute", rotate)
    assert conversation_store.get_runner_host_ids("runner-target") == [host_id]


def test_list_conversations_by_runner_id_filters(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Only conversations pinned to the queried runner are returned.

    The runner tunnel's connect/disconnect callbacks use this lookup to
    find the sessions whose ``create_session`` handshake (and the
    claude-native terminal bootstrap behind it) must be driven on
    reconnect — a wrong or empty result here means the terminal is
    silently never created.
    """
    bound = conversation_store.create_conversation(runner_id="runner_token_a")
    conversation_store.create_conversation(runner_id="runner_token_b")
    conversation_store.create_conversation()  # unbound

    result = conversation_store.list_conversations_by_runner_id("runner_token_a")

    # Exactly the bound conversation — proves the filter matched on the
    # column rather than returning a superset the caller must re-filter.
    assert [c.id for c in result] == [bound.id]
    assert result[0].runner_id == "runner_token_a"
    another = conversation_store.create_conversation(runner_id="runner_token_a")
    ids = sorted([bound.id, another.id])
    assert [
        row.id
        for row in conversation_store.list_conversations_by_runner_id("runner_token_a", limit=1)
    ] == ids[:1]
    assert [
        row.id
        for row in conversation_store.list_conversations_by_runner_id(
            "runner_token_a", limit=1, after=ids[0]
        )
    ] == ids[1:]
    assert (
        conversation_store.list_conversations_by_runner_id("runner_token_a", limit=1, after=ids[1])
        == []
    )


def test_list_conversations_by_runner_id_hydrates_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Conversations from the reconnect lookup carry their labels.

    ``_on_runner_connect`` sources conversations here and feeds them to
    the runner session-init envelope, which is built from
    ``conversation.labels``. If this path returns label-less entities the
    envelope ships empty labels, so a forked native session's fork
    directives (carry-history / source transcript id) never reach the
    runner and it launches without history. Guards that regression.
    """
    bound = conversation_store.create_conversation(runner_id="runner_token_a")
    conversation_store.set_labels(
        bound.id,
        {
            "omnigent.fork.carry_history": "1",
            "omnigent.fork.source_external_session_id": "src-claude-sid",
        },
    )

    result = conversation_store.list_conversations_by_runner_id("runner_token_a")

    assert [c.id for c in result] == [bound.id]
    assert result[0].labels == {
        "omnigent.fork.carry_history": "1",
        "omnigent.fork.source_external_session_id": "src-claude-sid",
    }


def test_bounded_list_conversations_by_runner_id_pages_and_chunks_matching_legacy(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded runner listing pages metadata, chunks conversations/labels, and matches legacy."""
    from omnigent.db.db_models import (
        SqlConversationLabel,
        SqlConversationMetadata,
        workspace_scope,
    )
    from omnigent.server.feature_flags import Feature
    from omnigent.session_recovery import RECOVERY_LABEL_PREFIX
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod
    from omnigent.stores.factory_delivery import RECEIPT_LABEL_PREFIX

    runner = "runner_bounded_target"
    created = [conversation_store.create_conversation(runner_id=runner) for _ in range(18)]
    # Bystander runner and another workspace must never leak into results.
    conversation_store.create_conversation(runner_id="runner_other")
    with workspace_scope(7):
        conversation_store.create_conversation(runner_id=runner)

    # Orphan metadata row with no matching conversations row must still be skipped.
    orphan_id = uuid.uuid4().hex
    with Session(conversation_store._engine) as sess, sess.begin():
        sess.add(
            SqlConversationMetadata(
                workspace_id=0,
                id=orphan_id,
                kind=1,
                runner_id=runner,
            )
        )

    # Seed varied labels: 0 on first, heavy (14 labels across both receipt sides) on one session
    # to force multi-page continuation, exact page-size (4 lower labels) on another to cover the
    # empty-tail continuation boundary, normal labels on others, plus hidden receipt/recovery.
    label_rows: list[SqlConversationLabel] = []
    heavy_conv = created[3]
    for idx in range(7):
        label_rows.append(
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=heavy_conv.id,
                key=f"a_heavy_{idx:02d}",
                value=f"low_{idx}",
                updated_at=1_700_000_000,
            )
        )
        label_rows.append(
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=heavy_conv.id,
                key=f"z_heavy_{idx:02d}",
                value=f"high_{idx}",
                updated_at=1_700_000_000,
            )
        )
    boundary_conv = created[4]
    for idx in range(3):
        label_rows.append(
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=boundary_conv.id,
                key=f"a_bound_{idx:02d}",
                value=f"bound_{idx}",
                updated_at=1_700_000_000,
            )
        )
    for conv in created[1:]:
        label_rows.append(
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=conv.id,
                key="a_common",
                value=conv.id[:6],
                updated_at=1_700_000_000,
            )
        )
        label_rows.append(
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=conv.id,
                key="z_common",
                value=conv.id[-6:],
                updated_at=1_700_000_000,
            )
        )
    label_rows.extend(
        [
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=heavy_conv.id,
                key=f"{RECEIPT_LABEL_PREFIX}001",
                value="receipt",
                updated_at=1_700_000_000,
            ),
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=heavy_conv.id,
                key=f"{RECOVERY_LABEL_PREFIX}phase",
                value="hidden",
                updated_at=1_700_000_000,
            ),
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=heavy_conv.id,
                key=EXPIRED_AUTOMATIC_LABEL,
                value="2",
                updated_at=1_700_000_000,
            ),
        ]
    )
    with Session(conversation_store._conv_engine) as sess, sess.begin():
        sess.add_all(label_rows)

    # Production defaults must keep each UNION ALL label batch within the 10,001-row bound.
    assert (
        2
        * store_mod._RUNNER_SESSION_LABELS_UNION_CONVS
        * store_mod._RUNNER_SESSION_LABELS_PAGE_SIZE
        <= 10_001
    )

    monkeypatch.setattr(store_mod, "_RUNNER_SESSIONS_PAGE_SIZE", 7)
    monkeypatch.setattr(store_mod, "_RUNNER_SESSIONS_ID_CHUNK_SIZE", 5)
    monkeypatch.setattr(store_mod, "_RUNNER_SESSION_LABELS_PAGE_SIZE", 4)
    monkeypatch.setattr(store_mod, "_RUNNER_SESSION_LABELS_UNION_CONVS", 3)

    sorted_ids = sorted(c.id for c in created)
    exact_keys = (
        "a_common",
        "z_common",
        "a_heavy_00",
        "z_heavy_06",
        "missing_k",
        "a_common",
        EXPIRED_AUTOMATIC_LABEL,
    )

    def _extract_limits(sql: str, params: Any) -> list[int]:
        if isinstance(params, dict):
            return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
        values: list[int] = []
        for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
            if match.group(1) is not None:
                values.append(int(match.group(1)))
            elif match.group(2) is not None:
                values.append(int(params[sql[: match.start()].count("?")]))
            else:
                values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
        return values

    def _count_in_items(sql: str, pattern: str) -> int:
        match = re.search(pattern, sql)
        assert match is not None, sql
        return match.group(1).count(",") + 1

    @contextmanager
    def _capture_sql_with_params() -> Iterator[list[tuple[str, Any]]]:
        captured: list[tuple[str, Any]] = []
        engines = list(
            dict.fromkeys([conversation_store._engine, conversation_store._conv_engine])
        )

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            captured.append((stmt, params))

        for eng in engines:
            event.listen(eng, "before_cursor_execute", _on_exec)
        try:
            yield captured
        finally:
            for eng in engines:
                event.remove(eng, "before_cursor_execute", _on_exec)

    dialect_name = conversation_store._conv_engine.dialect.name

    with serving_features(set()) as active:
        cases: list[dict[str, Any]] = [
            {},
            {"limit": 1},
            {"limit": 7},
            {"limit": 12},
            {"after": sorted_ids[5]},
            {"after": sorted_ids[-1]},
            {"limit": 5, "after": sorted_ids[3]},
            {"label_keys": ()},
            {"label_keys": exact_keys},
            {"limit": 10, "label_keys": ("a_common",)},
        ]
        for kwargs in cases:
            active.discard(Feature.BOUNDED_STORE_READS)
            off = conversation_store.list_conversations_by_runner_id(runner, **kwargs)
            active.add(Feature.BOUNDED_STORE_READS)
            on = conversation_store.list_conversations_by_runner_id(runner, **kwargs)
            if kwargs.get("limit") is not None:
                assert on == off, kwargs
            else:
                # Legacy limit=None has no ORDER BY; bounded always returns id order.
                assert on == sorted(off, key=lambda c: c.id), kwargs
                assert [c.id for c in on] == sorted(c.id for c in on)

        active.add(Feature.BOUNDED_STORE_READS)
        assert conversation_store.list_conversations_by_runner_id(runner, limit=0) == []

        # Verify SQL shape: flag OFF has unpaged metadata query; flag ON bounds every statement
        # and isolates each batch/continuation read into its own short-lived session.
        active.discard(Feature.BOUNDED_STORE_READS)
        with _capture_sql_with_params() as off_stmts:
            conversation_store.list_conversations_by_runner_id(runner)
        off_meta = [s for s, _ in off_stmts if "FROM omnigent_conversation_metadata" in s]
        assert len(off_meta) == 1 and "LIMIT" not in off_meta[0]

        active.add(Feature.BOUNDED_STORE_READS)
        conv_session_calls = 0
        orig_conv_session = conversation_store._conv_session

        def _counting_conv_session(*args: Any, **kwargs: Any) -> Any:
            nonlocal conv_session_calls
            conv_session_calls += 1
            return orig_conv_session(*args, **kwargs)

        monkeypatch.setattr(conversation_store, "_conv_session", _counting_conv_session)
        with _capture_sql_with_params() as on_stmts:
            conversation_store.list_conversations_by_runner_id(runner)
        on_meta = [(s, p) for s, p in on_stmts if "FROM omnigent_conversation_metadata" in s]
        on_convs = [(s, p) for s, p in on_stmts if "FROM conversations" in s]
        on_labels = [(s, p) for s, p in on_stmts if "FROM conversation_labels" in s]
        # 19 metadata rows (18 + 1 orphan) with page size 7 -> 3 pages (7 + 7 + 5).
        assert len(on_meta) == 3
        for stmt, params in on_meta:
            assert "ORDER BY omnigent_conversation_metadata.id" in stmt
            limits = _extract_limits(stmt, params)
            assert len(limits) == 1 and 1 <= limits[0] <= 7
            if dialect_name == "mysql":
                assert "FORCE INDEX (ix_conversation_metadata_runner_id)" in stmt
        # 19 ids with chunk size 5 -> 4 chunks, each probing <= 5 PKs.
        assert len(on_convs) == 4
        for stmt, _ in on_convs:
            assert _count_in_items(stmt, r"conversations\.id IN \(([^)]+)\)") <= 5
            if dialect_name == "mysql":
                assert "FORCE INDEX (PRIMARY)" in stmt
        # Every label read uses equality seeks (no IN on conversation_id, no OR) with LIMIT <= 4.
        assert on_labels
        union_stmts = [(s, p) for s, p in on_labels if "UNION ALL" in s]
        tail_stmts = [(s, p) for s, p in on_labels if "UNION ALL" not in s and ">" in s]
        if dialect_name != "sqlite":
            assert union_stmts
            assert all(s.count("UNION ALL") + 1 <= 2 * 3 for s, _ in union_stmts)
        # heavy_conv (7 low + 7 high -> 2 tails) + boundary_conv (4 low -> 1 empty tail) = 3 tails.
        assert len(tail_stmts) >= 3
        for stmt, params in on_labels:
            assert "conversation_labels.conversation_id IN" not in stmt
            assert " OR " not in stmt
            limits = _extract_limits(stmt, params)
            assert limits and all(1 <= val <= 4 for val in limits)
            assert sum(limits) <= 2 * 3 * 4
            if dialect_name == "mysql":
                assert "FORCE INDEX (PRIMARY)" in stmt
        # Conversations chunks (4) + separate label batches + continuation tails must each open
        # their own short-lived session rather than sharing one transaction across pages.
        assert conv_session_calls > len(on_convs) + 3

        # Exact-key label reads bound (id_count * key_count) <= chunk size and force PRIMARY.
        with _capture_sql_with_params() as exact_stmts:
            conversation_store.list_conversations_by_runner_id(runner, label_keys=exact_keys)
        exact_labels = [s for s, _ in exact_stmts if "FROM conversation_labels" in s]
        assert exact_labels
        for stmt in exact_labels:
            id_count = _count_in_items(
                stmt, r"conversation_labels\.conversation_id IN \(([^)]+)\)"
            )
            key_count = _count_in_items(stmt, r'conversation_labels\.[`"]?key[`"]? IN \(([^)]+)\)')
            assert id_count * key_count <= 5
            if dialect_name == "mysql":
                assert "FORCE INDEX (PRIMARY)" in stmt

        with _capture_sql_with_params() as no_label_stmts:
            conversation_store.list_conversations_by_runner_id(runner, label_keys=())
        assert [s for s, _ in no_label_stmts if "FROM conversation_labels" in s] == []


# ── Host id ─────────────────────────────────────────


def _register_host(db_uri: str, host_id: str) -> None:
    """
    Insert a ``hosts`` row so a conversation can reference ``host_id``.

    ``conversations.host_id`` is an FK to ``hosts.host_id`` (enforced
    under ``PRAGMA foreign_keys=ON``), so the referenced host must
    exist before a conversation can be bound to it. Shares ``db_uri``
    with the ``conversation_store`` fixture so both hit the same DB.

    :param db_uri: SQLite URI shared with the conversation store.
    :param host_id: Host identifier to register, e.g. ``"4f64b6ee625f4e8259185c35c6e63f3d"``.
    """
    HostStore(db_uri).upsert_on_connect(host_id, f"laptop-{host_id}", RESERVED_USER_LOCAL)


@pytest.mark.parametrize("keep_hostless", [False, True])
def test_reassign_runner_with_host_copies_trusted_binding(
    conversation_store: SqlAlchemyConversationStore, db_uri: str, keep_hostless: bool
) -> None:
    store = conversation_store
    host_id = "a" * 32
    _register_host(db_uri, host_id)
    for _ in range(2):
        store.create_conversation(
            runner_id="runner-trusted",
            host_id=host_id,
            workspace="/trusted/worktree",
            git_branch="feature/trusted",
        )
    target = store.create_conversation(workspace="/caller/path", git_branch="caller-branch")
    queries = []

    def capture(_connection, _cursor, statement, parameters, _context, _executemany):
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "omnigent_conversation_metadata.runner_id =" in statement
        ):
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        store.reassign_runner_with_host(
            target.id,
            host_id,
            "runner-trusted",
            expected_runner_id=None,
            keep_hostless=keep_hostless,
        )
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)

    saved = store.get_conversation(target.id)
    assert saved.runner_id == "runner-trusted"
    if keep_hostless:
        assert (saved.host_id, saved.workspace, saved.git_branch) == (
            None,
            "/caller/path",
            "caller-branch",
        )
    else:
        assert (saved.host_id, saved.workspace, saved.git_branch) == (
            host_id,
            "/trusted/worktree",
            "feature/trusted",
        )

    assert len(queries) == 1
    statement, parameters = queries[0]
    assert "LIMIT" in statement.upper()
    with store._engine.connect() as connection:
        assert len(connection.exec_driver_sql(statement, parameters).all()) == 3
        if store._engine.dialect.name == "sqlite":
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
            assert any(
                f"ix_conversation_metadata_{field}_id" in plan
                and f"workspace_id=? AND {field}_id=?" in plan
                for field in ("runner",)
            ), plan
            assert "SCAN" not in plan, plan
            assert "TEMP B-TREE" not in plan, plan


def test_reassign_runner_with_host_rejects_stale_expected_runner(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    store = conversation_store
    host_id = "a" * 32
    _register_host(db_uri, host_id)
    store.create_conversation(
        runner_id="runner-replacement",
        host_id=host_id,
        workspace="/trusted/worktree",
        git_branch="feature/trusted",
    )
    target = store.create_conversation(
        runner_id="runner-current", workspace="/original/path", git_branch="original-branch"
    )

    with pytest.raises(ValueError, match="session binding changed"):
        store.reassign_runner_with_host(
            target.id, host_id, "runner-replacement", expected_runner_id="runner-stale"
        )

    saved = store.get_conversation(target.id)
    assert (saved.runner_id, saved.host_id, saved.workspace, saved.git_branch) == (
        "runner-current",
        None,
        "/original/path",
        "original-branch",
    )


@pytest.mark.parametrize("operation", ["rotate", "rollback"])
def test_runner_transfer_bounds_residual_host_filter(conversation_store, db_uri, operation):
    from sqlalchemy import insert

    from omnigent.db.db_models import SqlConversationMetadata

    store = conversation_store
    host_id, runner_id = "a" * 32, "runner-with-hostless-history"
    _register_host(db_uri, host_id)
    previous = store.create_conversation(conversation_id="f" * 32)
    store.set_host_id(previous.id, host_id, "/workspace")
    store.replace_runner_id(previous.id, runner_id)
    with store._session_immediate("seed_hostless_runner_history") as transaction:
        transaction.execute(
            insert(SqlConversationMetadata),
            [{"id": f"{i:032x}", "runner_id": runner_id} for i in range(1, 251)],
        )
    store.create_conversation(
        conversation_id="e" * 32, runner_id=runner_id, host_id=host_id, workspace="/workspace"
    )
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT") and "runner_id =" in statement:
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        if operation == "rotate":
            with pytest.raises(ValueError, match="Bind the replacement session"):
                store.reassign_runner_with_host(
                    previous.id, host_id, None, expected_runner_id=runner_id
                )
        else:
            assert not store.rollback_runner_reassignment(
                previous, expected_runner_id=runner_id, expected_host_id=host_id
            )
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)
    assert store.get_conversation(previous.id).runner_id == runner_id
    assert len(queries) == 1
    statement, parameters = queries[0]
    assert "host_id =" not in statement
    with store._engine.connect() as connection:
        assert len(connection.exec_driver_sql(statement, parameters).all()) == 201
        if store._engine.dialect.name == "sqlite":
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
            assert "ix_conversation_metadata_runner_id" in plan
            assert "SCAN" not in plan and "TEMP B-TREE" not in plan


def test_reassign_runner_with_host_concurrent_detaches_keep_one_direct_binding(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from omnigent.db.db_models import current_workspace_id, workspace_scope

    store = conversation_store
    host_id, runner_id = "a" * 32, "runner-shared"
    workspace_id = current_workspace_id()
    _register_host(db_uri, host_id)
    sessions = [
        store.create_conversation(runner_id=runner_id, host_id=host_id, workspace="/trusted")
        for _ in range(2)
    ]
    store.create_conversation(runner_id=runner_id)
    ready = Barrier(2, timeout=10)

    def detach(session_id: str) -> str | None:
        with workspace_scope(workspace_id):
            ready.wait()
            try:
                store.reassign_runner_with_host(
                    session_id, host_id, None, expected_runner_id=runner_id
                )
            except ValueError as error:
                return str(error)
        return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(detach, [session.id for session in sessions]))

    assert outcomes.count(None) == 1
    assert [outcome for outcome in outcomes if outcome is not None] == [
        "Bind the replacement session before detaching the managed runner"
    ]
    saved = [store.get_conversation(session.id) for session in sessions]
    assert sum(session.runner_id == runner_id for session in saved) == 1
    assert sum(session.runner_id is None for session in saved) == 1
    assert all(session.host_id == host_id for session in saved)
    assert store.get_runner_host_ids(runner_id) == [host_id]


def test_host_id_defaults_to_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A freshly created conversation has ``host_id=None``.

    If not None, the entity dataclass or the row→entity converter
    is fabricating a default instead of reflecting the SQL NULL.
    """
    conv = conversation_store.create_conversation()
    assert conv.host_id is None
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.host_id is None


def test_create_conversation_with_host_id(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """
    Verify that host_id passed to create_conversation is persisted
    and survives a round-trip through the DB.

    Pass ``workspace`` alongside ``host_id`` because the schema's
    ``ck_conversations_workspace_required_for_host`` constraint
    forbids the (host_id NOT NULL, workspace NULL) combination —
    sessions targeting a host always need a path to launch in.
    If the fetched host_id doesn't match, either the INSERT is
    dropping the column or the row→entity converter is skipping it.
    """
    # host_id is an FK to hosts.host_id, so the host must exist first.
    _register_host(db_uri, "4f64b6ee625f4e8259185c35c6e63f3d")
    conv = conversation_store.create_conversation(
        host_id="4f64b6ee625f4e8259185c35c6e63f3d",
        workspace="/Users/corey/projects/myapp",
    )
    assert conv.host_id == "4f64b6ee625f4e8259185c35c6e63f3d"
    assert conv.workspace == "/Users/corey/projects/myapp"

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.host_id == "4f64b6ee625f4e8259185c35c6e63f3d"
    assert fetched.workspace == "/Users/corey/projects/myapp"


def test_create_conversation_with_git_branch(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify git_branch passed to create_conversation persists and
    round-trips through the DB.

    If the fetched git_branch doesn't match, either the INSERT drops
    the column (bad migration / model) or the row→entity converter
    skips it — both would break the delete-dialog cleanup gate, which
    keys off ``git_branch IS NOT NULL``.
    """
    conv = conversation_store.create_conversation(git_branch="feature/login")
    assert conv.git_branch == "feature/login"
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.git_branch == "feature/login"


def test_create_conversation_git_branch_defaults_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify git_branch defaults to None for sessions with no worktree.

    A non-None default would make every session look like a worktree
    session and wrongly surface the "delete local branch" checkbox.
    """
    conv = conversation_store.create_conversation()
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.git_branch is None


def test_set_host_id(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """
    Verify that set_host_id updates the column and persists.

    The conversation is created with ``workspace`` already set so
    that the post-update row satisfies
    ``ck_conversations_workspace_required_for_host``. Without a
    pre-existing workspace, the UPDATE that introduces ``host_id``
    would be blocked by the check constraint.

    If the fetched value is still None after set_host_id, the UPDATE
    statement is not executing or not committing.
    """
    # host_id is an FK to hosts.host_id, so the host must exist first.
    _register_host(db_uri, "292dfcdf8a31f1319b469f4fa179ac6b")
    # Pre-set workspace so the host_id update doesn't violate the
    # workspace-required-for-host check constraint.
    conv = conversation_store.create_conversation(
        workspace="/Users/corey/projects/myapp",
    )
    assert conv.host_id is None
    assert conv.workspace == "/Users/corey/projects/myapp"

    updated = conversation_store.set_host_id(conv.id, "292dfcdf8a31f1319b469f4fa179ac6b")
    assert updated.host_id == "292dfcdf8a31f1319b469f4fa179ac6b"

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.host_id == "292dfcdf8a31f1319b469f4fa179ac6b"
    assert fetched.workspace == "/Users/corey/projects/myapp"


def test_set_host_id_missing_conversation_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify that set_host_id raises ConversationNotFoundError for
    a nonexistent conversation.

    If it silently succeeds, the guard clause is missing and a
    stale host_id could be written to a phantom row.
    """
    from omnigent.stores.conversation_store import ConversationNotFoundError

    with pytest.raises(ConversationNotFoundError):
        conversation_store.set_host_id(
            "ad563e906854634c49e1a6fd2fbb31d4", "2173662ad94ab46f03cfbdd5f968d22b"
        )


def test_set_host_id_with_workspace_satisfies_constraint(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """
    Verify set_host_id(host_id, workspace) writes both columns so
    the row satisfies ck_conversations_workspace_required_for_host.

    The launch-runner endpoint binds host_id post-create on rows
    that may have NULL workspace; without the workspace argument,
    the UPDATE would violate the check constraint and 500 the
    request.
    """
    # host_id is an FK to hosts.host_id, so the host must exist first.
    _register_host(db_uri, "8f48061706cb92d5e7cd7c4aadc56ef0")
    conv = conversation_store.create_conversation()
    assert conv.host_id is None
    assert conv.workspace is None

    updated = conversation_store.set_host_id(
        conv.id,
        "8f48061706cb92d5e7cd7c4aadc56ef0",
        workspace="/Users/corey/projects/myapp",
    )
    assert updated.host_id == "8f48061706cb92d5e7cd7c4aadc56ef0"
    assert updated.workspace == "/Users/corey/projects/myapp"


@pytest.mark.parametrize(
    ("move_host", "workspace", "git_branch", "expected_branch"),
    [
        pytest.param(True, "/repo/worktree", None, None, id="different-host-same-path"),
        pytest.param(True, None, None, None, id="different-host-omitted-workspace"),
        pytest.param(False, "/repo/other", None, None, id="different-workspace"),
        pytest.param(False, "/repo/worktree", None, "feature/source", id="same-binding"),
        pytest.param(False, None, None, "feature/source", id="same-host-omitted-workspace"),
        pytest.param(True, "/repo/other", "feature/new", "feature/new", id="move-with-branch"),
        pytest.param(False, "/repo/worktree", "feature/new", "feature/new", id="replace-branch"),
    ],
)
def test_set_host_id_keeps_git_branch_with_its_workspace(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    move_host: bool,
    workspace: str | None,
    git_branch: str | None,
    expected_branch: str | None,
) -> None:
    """A moved session must not reuse its former worktree branch for side chats."""
    original_host = "292dfcdf8a31f1319b469f4fa179ac6b"
    other_host = "8f48061706cb92d5e7cd7c4aadc56ef0"
    _register_host(db_uri, original_host)
    _register_host(db_uri, other_host)
    conv = conversation_store.create_conversation(
        host_id=original_host,
        workspace="/repo/worktree",
        git_branch="feature/source",
    )
    target_host = other_host if move_host else original_host

    updated = conversation_store.set_host_id(
        conv.id, target_host, workspace=workspace, git_branch=git_branch
    )

    assert updated.git_branch == expected_branch
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.host_id == target_host
    assert fetched.workspace == (workspace or "/repo/worktree")
    assert fetched.git_branch == expected_branch
    assert fetched.updated_at == conv.updated_at


def test_clear_host_binding_nulls_all_binding_fields(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """
    clear_host_binding NULLs host_id/workspace/git_branch/runner_id together.

    This is the failed-bind rollback primitive: after a worktree launch
    fails and the worktree is removed, the session must not keep pointing
    at the deleted worktree/branch or stay runner-bound. This fully
    reverts to unbound. A leftover git_branch here would wrongly satisfy
    worktree-cleanup paths (git_branch IS NOT NULL); a leftover runner_id
    would block the picker's retry on the atomic set_runner_id CAS.
    """
    _register_host(db_uri, "873f058a4a48002a654a80be0ee09bfb")
    conv = conversation_store.create_conversation()
    # Fully bind it the way a worktree launch would: host + worktree path
    # + branch, then a runner.
    conversation_store.set_host_id(
        conv.id,
        "873f058a4a48002a654a80be0ee09bfb",
        workspace="/Users/corey/repo-worktrees/feature-x",
        git_branch="feature/x",
    )
    assert conversation_store.set_runner_id(conv.id, "runner_token_abc") is True
    bound = conversation_store.get_conversation(conv.id)
    assert bound is not None
    # Precondition: every binding field is set (so the assertions below
    # prove clearing, not a no-op on already-empty fields).
    assert bound.host_id == "873f058a4a48002a654a80be0ee09bfb"
    assert bound.workspace == "/Users/corey/repo-worktrees/feature-x"
    assert bound.git_branch == "feature/x"
    assert bound.runner_id == "runner_token_abc"

    cleared = conversation_store.clear_host_binding(conv.id)
    assert cleared.host_id is None
    assert cleared.workspace is None
    assert cleared.git_branch is None
    assert cleared.runner_id is None
    # Persisted, not just returned: a re-fetch must agree.
    refetched = conversation_store.get_conversation(conv.id)
    assert refetched is not None
    assert refetched.host_id is None
    assert refetched.workspace is None
    assert refetched.git_branch is None
    assert refetched.runner_id is None
    # And the session can be re-bound (the CAS sees runner_id IS NULL).
    assert conversation_store.set_runner_id(conv.id, "runner_token_retry") is True


def test_clear_host_binding_missing_conversation_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """clear_host_binding raises for an unknown conversation id."""
    from omnigent.stores.conversation_store import ConversationNotFoundError

    with pytest.raises(ConversationNotFoundError):
        conversation_store.clear_host_binding("ad563e906854634c49e1a6fd2fbb31d4")


def test_create_session_with_agent_records_workspace(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_session_with_agent stores workspace=<value> on the
    conversation row.

    The CLI calls this path with ``workspace=os.getcwd()`` so the
    Web UI can show "running locally in <workspace>" for sessions
    started outside the Web UI. If the column isn't populated, the
    Web UI shows "(no workspace)" and the user can't tell where the
    session is running.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="28373c2f7c4d68719e6dbc4b9599b9b0",
        agent_name="cli-test-agent",
        agent_bundle_location="28373c2f7c4d68719e6dbc4b9599b9b0/bundle1",
        agent_description=None,
        workspace="/Users/corey/projects/cli-launch",
    )

    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    assert fetched.workspace == "/Users/corey/projects/cli-launch"
    assert fetched.host_id is None


def test_create_session_with_agent_records_host_id_with_workspace(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_session_with_agent persists host_id alongside workspace.

    The multipart ``POST /v1/sessions`` form accepts ``metadata.host_id``
    for launching the bundled session's runner on an external host; the
    binding must land on the row at creation so the launch flow (and the
    session snapshot) sees it. Before this parameter existed, the
    bundled-create path silently dropped the caller's host binding.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="5b6cf1f0662a1eab8722ca44e9d0b111",
        agent_name="host-bound-bundle-agent",
        agent_bundle_location="5b6cf1f0662a1eab8722ca44e9d0b111/bundle1",
        agent_description=None,
        workspace="/Users/corey/projects/bundled",
        host_id="3f866cafac81246fb60ae6ceb1a738da",
    )

    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    assert fetched.host_id == "3f866cafac81246fb60ae6ceb1a738da"
    assert fetched.workspace == "/Users/corey/projects/bundled"


def test_create_session_with_agent_host_id_requires_workspace(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify host_id without a workspace is rejected at insert.

    The ``workspace_required_for_host`` check constraint guards the
    pairing; a caller that validated ``host_id`` but forgot the
    workspace must fail loudly instead of writing a row the launch
    flow can't use.
    """
    # MySQL reports check-constraint violations (error 3819) as
    # OperationalError rather than IntegrityError.
    from sqlalchemy.exc import IntegrityError, OperationalError

    with pytest.raises((IntegrityError, OperationalError)):
        conversation_store.create_session_with_agent(
            agent_id="9d1de2b7dd35c74faf05ff54c99ab222",
            agent_name="host-no-ws-agent",
            agent_bundle_location="9d1de2b7dd35c74faf05ff54c99ab222/bundle1",
            agent_description=None,
            host_id="3f866cafac81246fb60ae6ceb1a738da",
        )


def test_create_session_with_agent_workspace_defaults_to_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_session_with_agent leaves workspace NULL when no
    value is passed.

    Headless API callers (no host, no terminal cwd) shouldn't be
    forced to invent a workspace. The check constraint allows
    NULL workspace when host_id is also NULL — this test pins
    that path through the public method.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="f8ec0ed35d503406f640ae51bf44c7f7",
        agent_name="no-ws-agent",
        agent_bundle_location="f8ec0ed35d503406f640ae51bf44c7f7/bundle1",
        agent_description=None,
    )
    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    assert fetched.workspace is None


def test_create_session_with_agent_records_terminal_launch_args(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_session_with_agent persists terminal_launch_args as
    a JSON list that round-trips back to a real ``list[str]``.

    The native wrappers set these at create-time so a daemon- or
    server-launched runner can reconstruct the terminal command. If
    the JSON encode (row builder) or decode (converter) is broken,
    the fetched value would be a raw JSON string or ``None`` instead
    of the list, and the runner would launch with the wrong args.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="df7e0acd3e245704fe6b286dbfd4ded9",
        agent_name="cli-test-agent",
        agent_bundle_location="df7e0acd3e245704fe6b286dbfd4ded9/bundle1",
        agent_description=None,
        terminal_launch_args=["--dangerously-skip-permissions", "--model", "opus"],
    )

    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    # Exact list (order + content) proves the value traversed
    # encode→DB→decode intact, not just "something non-null".
    assert fetched.terminal_launch_args == [
        "--dangerously-skip-permissions",
        "--model",
        "opus",
    ]


def test_create_session_with_agent_terminal_launch_args_defaults_to_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_session_with_agent leaves terminal_launch_args NULL
    when no value is passed.

    Non-native sessions (the common case) must not carry launch args.
    A NULL column must decode to ``None`` — not ``[]`` or ``"null"`` —
    so downstream code can distinguish "no native launch" from "native
    launch with zero extra args".
    """
    created = conversation_store.create_session_with_agent(
        agent_id="a4b69df8a4ccfd0bea607c33acb68493",
        agent_name="no-tla-agent",
        agent_bundle_location="a4b69df8a4ccfd0bea607c33acb68493/bundle1",
        agent_description=None,
    )
    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    assert fetched.terminal_launch_args is None


@pytest.mark.parametrize(
    "approval_label", [None, PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY]
)
def test_create_session_with_agent_links_parent_and_inherits_root(
    conversation_store: SqlAlchemyConversationStore,
    approval_label: str | None,
) -> None:
    """
    Verify create_session_with_agent with parent_conversation_id creates
    a sub-agent child that inherits the parent's spawn-tree root and
    runner binding.

    This is the bundle-mode ``sys_session_create`` path: the multipart
    create must produce the same parent/kind/root/runner shape as the
    JSON child create, or tree-scoped reads (``sys_session_get_history``
    matches on ``root_conversation_id``) and runner co-location would
    silently break for bundle-created children.
    """
    parent = conversation_store.create_conversation(
        runner_id="runner_swa1", labels={approval_label: "1"} if approval_label else None
    )
    created = conversation_store.create_session_with_agent(
        agent_id="9d05fc5310e5daf30deff6eaf5ecfbc8",
        agent_name="bundle-child-agent",
        agent_bundle_location="9d05fc5310e5daf30deff6eaf5ecfbc8/bundle1",
        agent_description=None,
        parent_conversation_id=parent.id,
        runner_id=parent.runner_id,
    )

    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    assert fetched.parent_conversation_id == parent.id
    # Child rows are sub-agent kind — sys_session_list filters on this.
    assert fetched.kind == "sub_agent"
    # Root must be the PARENT's root (== parent.id for a top-level
    # parent), not the child's own id — otherwise the child lands in
    # its own one-row tree and tree-scoped tools can't see it.
    assert fetched.root_conversation_id == parent.root_conversation_id
    assert fetched.runner_id == "runner_swa1"
    assert fetched.labels.get(ROLE_APPROVAL_REQUIRED_LABEL_KEY) == (
        "1" if approval_label else None
    )


def test_create_session_with_agent_top_level_unchanged(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify the no-parent path still creates a top-level default row.

    The parent support must not disturb the existing multipart create
    contract (CLI ``omnigent run`` sessions): kind stays "default",
    no parent link, and the row roots its own tree.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="8d0934d981d62b34d0e1fe28b44c55e4",
        agent_name="top-level-agent",
        agent_bundle_location="8d0934d981d62b34d0e1fe28b44c55e4/bundle1",
        agent_description=None,
    )
    fetched = conversation_store.get_conversation(created.conversation.id)
    assert fetched is not None
    assert fetched.parent_conversation_id is None
    assert fetched.kind == "default"
    assert fetched.root_conversation_id == created.conversation.id
    assert fetched.runner_id is None


def test_create_session_with_agent_missing_parent_fails_loud(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify a nonexistent parent_conversation_id raises
    ConversationNotFoundError instead of silently creating an orphan.

    The route authorizes the parent before calling the store, but the
    parent can be deleted between the check and the insert — the store
    must fail loud so no half-linked child row (and no orphaned agent
    row) is committed.
    """
    from omnigent.stores.conversation_store import ConversationNotFoundError

    with pytest.raises(ConversationNotFoundError):
        conversation_store.create_session_with_agent(
            agent_id="bcde8586d4addf002f0c904bbd000dad",
            agent_name="orphan-agent",
            agent_bundle_location="bcde8586d4addf002f0c904bbd000dad/bundle1",
            agent_description=None,
            parent_conversation_id="1d0b12236c77f69f5073a53583de1a3f",
        )
    # The transaction rolled back: no agent row leaked either.
    assert conversation_store.get_conversation("1d0b12236c77f69f5073a53583de1a3f") is None


def test_create_conversation_records_terminal_launch_args(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_conversation persists terminal_launch_args as a JSON
    list that round-trips back to a real ``list[str]``.

    This is the JSON ``POST /v1/sessions`` path (web permission-mode
    selector), distinct from create_session_with_agent (multipart). If
    the row builder skipped the JSON encode or the converter the decode,
    the fetched value would be ``None`` or a raw string and the runner
    would launch claude without the chosen --permission-mode.
    """
    created = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "bypassPermissions"],
    )
    fetched = conversation_store.get_conversation(created.id)
    assert fetched is not None
    # Exact list (order preserved) proves the value traversed
    # encode→DB→decode intact.
    assert fetched.terminal_launch_args == ["--permission-mode", "bypassPermissions"]


def test_create_conversation_terminal_launch_args_defaults_to_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify create_conversation leaves terminal_launch_args NULL when no
    value is passed.

    Non-native / auto-mode-off sessions (the common case) must not
    carry launch args; a NULL column must decode to ``None``, not
    ``[]``, so the runner distinguishes "no native launch" from
    "native launch with zero extra args".
    """
    created = conversation_store.create_conversation()
    fetched = conversation_store.get_conversation(created.id)
    assert fetched is not None
    assert fetched.terminal_launch_args is None


def test_update_conversation_replaces_terminal_launch_args(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify update_conversation replaces terminal_launch_args wholesale
    (last-write-wins) and that ``None`` leaves the stored value
    unchanged.

    This pins the resume semantics from
    designs/NATIVE_RUNNER_SERVER_LAUNCH.md: a cold resume with new
    flags overwrites the prior set rather than appending to it. If the
    store appended instead of replacing, the second assertion would
    see the concatenation and fail — which is exactly the bug that
    would make repeated resumes accumulate stale/conflicting flags.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="1e86f0ad04829bc03ee95dfa02291e33",
        agent_name="update-agent",
        agent_bundle_location="1e86f0ad04829bc03ee95dfa02291e33/bundle1",
        agent_description=None,
        terminal_launch_args=["--model", "opus"],
    )
    conv_id = created.conversation.id

    replaced = conversation_store.update_conversation(
        conv_id,
        terminal_launch_args=["--verbose"],
    )
    assert replaced is not None
    # Replaced, NOT appended: ["--model", "opus", "--verbose"] would
    # mean the store concatenated across launches (the bug).
    assert replaced.terminal_launch_args == ["--verbose"]

    # None must leave the prior value intact (matches the
    # reasoning_effort / model_override "None = unchanged" contract).
    unchanged = conversation_store.update_conversation(conv_id, title="renamed")
    assert unchanged is not None
    assert unchanged.terminal_launch_args == ["--verbose"]


def test_update_conversation_terminal_launch_args_empty_list_distinct_from_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify an explicitly-empty arg list round-trips as ``[]`` and stays
    distinct from the NULL/None "leave unchanged" sentinel.

    The store uses ``None`` to mean "leave unchanged", so an empty
    list must be storable as a real, retrievable ``[]`` — otherwise a
    caller clearing args back to none-extra would be silently ignored.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="85f2913caabe8215094e0d0cba22ad57",
        agent_name="empty-agent",
        agent_bundle_location="85f2913caabe8215094e0d0cba22ad57/bundle1",
        agent_description=None,
        terminal_launch_args=["--model", "opus"],
    )
    updated = conversation_store.update_conversation(
        created.conversation.id,
        terminal_launch_args=[],
    )
    assert updated is not None
    # "[]" is a truthy JSON string, so the converter must decode it to
    # an empty list — not collapse it to None the way a NULL column does.
    assert updated.terminal_launch_args == []


def test_update_conversation_share_workspace_files_round_trips(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The share-workspace-files opt-in persists as a two-state flag.

    ``True`` stores the share, ``False`` clears it back to the unshared
    default, and ``None`` (the default arg) leaves whatever was stored
    untouched — the same "None = unchanged" contract as the other
    per-session overrides. A fresh session starts unshared.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="c0ffee00c0ffee00c0ffee00c0ffee00",
        agent_name="share-agent",
        agent_bundle_location="c0ffee00c0ffee00c0ffee00c0ffee00/bundle1",
        agent_description=None,
    )
    conv_id = created.conversation.id
    # Default: unshared.
    assert created.conversation.share_workspace_files is False

    shared = conversation_store.update_conversation(conv_id, share_workspace_files=True)
    assert shared is not None
    assert shared.share_workspace_files is True
    # Survives a reload (decoded from the persisted override blob).
    assert conversation_store.get_conversation(conv_id).share_workspace_files is True

    # None leaves it on.
    untouched = conversation_store.update_conversation(conv_id, title="renamed")
    assert untouched is not None
    assert untouched.share_workspace_files is True

    # False clears it back to the default.
    cleared = conversation_store.update_conversation(conv_id, share_workspace_files=False)
    assert cleared is not None
    assert cleared.share_workspace_files is False
    assert conversation_store.get_conversation(conv_id).share_workspace_files is False


@pytest.mark.parametrize("continue_source", [True, False])
def test_only_a_continuation_keeps_the_shared_workspace_files(
    conversation_store: SqlAlchemyConversationStore, continue_source: bool
) -> None:
    """A continuation of a session sharing its files shares them too; a fork starts unshared.

    The continuation carries on the same chat in the same workspace and is
    shared exactly as its source, so the owner's opt-in carries over. An
    ordinary fork is a new session the owner has not shared files for.
    """
    source = conversation_store.create_conversation(host_id=uuid.uuid4().hex, workspace="/work")
    conversation_store.update_conversation(source.id, share_workspace_files=True)

    fork = conversation_store.fork_conversation(
        source.id, copy_items=False, continue_source=continue_source
    )

    forked = conversation_store.get_conversation(fork.id)
    assert forked is not None
    assert forked.share_workspace_files is continue_source


def test_set_host_id_no_workspace_fails_when_row_has_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Verify that calling set_host_id without a workspace argument
    on a row whose workspace is NULL raises IntegrityError.

    Pins the contract that set_host_id can't bypass the check
    constraint by accident. Callers must pass a workspace when
    binding to a host on a row that doesn't already have one.
    """
    from sqlalchemy.exc import IntegrityError, OperationalError

    conv = conversation_store.create_conversation()
    assert conv.workspace is None

    with pytest.raises((IntegrityError, OperationalError)):
        conversation_store.set_host_id(conv.id, "1aaae06a39eb66a54f9d97f8e9592155")


# ── Workspace ───────────────────────────────────────


def test_workspace_defaults_to_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A freshly created conversation has ``workspace=None`` when no
    workspace is passed.

    Load-bearing because the entity must mirror the DB's NULL state
    rather than substituting an empty string — empty-string defaults
    on path columns mask the "never set" case and would launch the
    runner in the host daemon's process cwd, which is rarely correct.
    """
    conv = conversation_store.create_conversation()
    assert conv.workspace is None
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.workspace is None


def test_workspace_persists_for_cli_session_without_host_id(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A CLI session can record its starting cwd without a host_id.

    Pairs with the schema-level test in ``tests/db/test_migration_workspace.py``
    that proves the check constraint is one-way (host_id requires
    workspace, not the reverse). This test exercises the same path
    through the store interface to catch regressions where the store
    layer might add a stricter rule than the schema enforces.
    """
    conv = conversation_store.create_conversation(
        workspace="/Users/corey/projects/cli-launched",
    )
    assert conv.host_id is None
    assert conv.workspace == "/Users/corey/projects/cli-launched"

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.host_id is None
    assert fetched.workspace == "/Users/corey/projects/cli-launched"


def test_create_conversation_with_host_id_no_workspace_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Creating a conversation with host_id but no workspace raises
    IntegrityError from the check constraint.

    The store deliberately does NOT add a Python-side guard here:
    the check constraint is the canonical enforcement, and adding a
    duplicate guard at the store would diverge from the schema in
    confusing ways. This test pins the contract: violating the
    constraint surfaces as IntegrityError, callers can catch it,
    and the row is never written.
    """
    from sqlalchemy.exc import IntegrityError, OperationalError

    with pytest.raises((IntegrityError, OperationalError)):
        conversation_store.create_conversation(host_id="abb32306b80732bdfa6153b2f5f6eb92")


# ── External session id ─────────────────────────────


def test_external_session_id_defaults_to_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A freshly created conversation has ``external_session_id=None``.

    Load-bearing because a non-None default would mean the entity
    dataclass is masking the SQL NULL — the wrapper bridge wouldn't
    be able to tell "not yet observed" from "set to empty".
    """
    conv = conversation_store.create_conversation()
    assert conv.external_session_id is None
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    # Read-back through get_conversation goes through the row→entity
    # converter; this proves the column flows from DB row to entity.
    assert fetched.external_session_id is None


def test_set_external_session_id_first_call_persists(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """First write transitions NULL → value and is visible on read-back."""
    conv = conversation_store.create_conversation()
    updated = conversation_store.set_external_session_id(
        conv.id,
        "a1b2c3d4-1234-5678-9abc-def012345678",
    )
    # The returned entity reflects the write — the route's
    # response builder reads this snapshot rather than issuing a
    # follow-up GET.
    assert updated.external_session_id == "a1b2c3d4-1234-5678-9abc-def012345678"
    # Independent read-back proves the column was actually committed
    # (not just held in the returned dataclass).
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.external_session_id == "a1b2c3d4-1234-5678-9abc-def012345678"


def test_set_external_session_id_same_value_is_idempotent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Re-writing the same value is a no-op and does not raise.

    The wrapper bridge may observe the Claude session id across many
    hook events; the latch in the forwarder limits this to one PATCH
    per process, but a second forwarder process for the same conv
    (server bounce, hot reload) would race-write the same value. The
    store must accept that without surfacing a spurious error.
    """
    conv = conversation_store.create_conversation()
    first = conversation_store.set_external_session_id(conv.id, "sid-1")
    second = conversation_store.set_external_session_id(conv.id, "sid-1")
    assert first.external_session_id == "sid-1"
    assert second.external_session_id == "sid-1"
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.external_session_id == "sid-1"


def test_find_conversation_by_external_session_id_matches_column_without_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The lookup keys off the metadata column, so a native run (no import
    labels) is found — this is what lets an import dedupe against it."""
    conv = conversation_store.create_conversation(title="native run")
    conversation_store.set_external_session_id(conv.id, "sid-native")

    found = conversation_store.find_conversation_by_external_session_id("sid-native")
    assert found is not None
    assert found.id == conv.id
    assert conversation_store.find_conversation_by_external_session_id("sid-absent") is None


def test_existing_external_session_ids_probes_each_id_for_at_most_one_row(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A remembered id set is checked one id at a time, each probe reading at most one row.

    External ids are not unique, so a single IN lookup could read every copy of a
    duplicated id. The bind style differs by dialect (``?``, ``%s``, ``%(name)s``), so
    the LIMIT is checked as each dialect renders it, not as one dialect's parameters.
    """
    for session_id in ("dup", "dup", "other"):
        conv = conversation_store.create_conversation()
        conversation_store.set_external_session_id(conv.id, session_id)

    for dialect in (sqlite.dialect(), postgresql.dialect(), mysql.dialect()):
        compiled = _external_session_probe("dup", 0).compile(
            dialect=dialect, compile_kwargs={"literal_binds": True}
        )
        assert re.search(r"\bLIMIT 1\b", str(compiled)), str(compiled)

    probes: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT") and "limit" in statement.lower():
            probes.append(statement)

    event.listen(conversation_store._engine, "before_cursor_execute", capture)
    try:
        present = conversation_store.existing_external_session_ids(["dup", "gone", "other"])
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", capture)

    assert present == {"dup", "other"}
    assert len(probes) == 3
    assert conversation_store.existing_external_session_ids([]) == set()


def test_existing_external_session_ids_probes_at_most_the_bound_per_call(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    probes: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT") and "limit" in statement.lower():
            probes.append(statement)

    ids = [f"absent-{i}" for i in range(_MAX_EXTERNAL_ID_PROBES + 5)]
    event.listen(conversation_store._engine, "before_cursor_execute", capture)
    try:
        assert conversation_store.existing_external_session_ids(ids) == set()
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", capture)
    assert len(probes) == _MAX_EXTERNAL_ID_PROBES


@pytest.mark.asyncio
async def test_existing_external_session_ids_skips_a_metadata_row_whose_conversation_is_gone(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A delete commits the conversation rows before its metadata cleanup, best effort.

    When that cleanup fails the metadata row stays behind. Its id must not count as
    imported, or the session is skipped on a re-run and never comes back.
    """
    conv = conversation_store.create_conversation()
    conversation_store.set_external_session_id(conv.id, "orphaned")
    assert conversation_store.existing_external_session_ids(["orphaned"]) == {"orphaned"}

    cleanup = conversation_store._session_immediate

    class _CleanupFails:
        """A metadata transaction that fails, as the cleanup's best-effort write can."""

        engine = cleanup.engine
        query_name_prefix = cleanup.query_name_prefix

        def __call__(self, query_name: str):
            raise OperationalError(query_name, {}, RuntimeError("metadata cleanup failed"))

    with patch.object(conversation_store, "_session_immediate", _CleanupFails()):
        assert await conversation_store.delete_conversation(conv.id) is True
    assert conversation_store.get_conversation(conv.id) is None
    assert conversation_store.existing_external_session_ids(["orphaned"]) == set()


def test_find_conversation_by_external_session_id_returns_earliest(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When duplicates already exist for one id, the earliest-created wins.

    ``created_at`` is integer seconds, so the two rows would otherwise tie and
    fall back to the (random) id order; pin distinct stamps to assert the
    created_at ordering itself.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    first = conversation_store.create_conversation(title="first")
    conversation_store.set_external_session_id(first.id, "sid-dupe")
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 2000)
    second = conversation_store.create_conversation(title="second")
    conversation_store.set_external_session_id(second.id, "sid-dupe")
    monkeypatch.setattr(store_mod, "now_epoch", lambda: 500)
    earliest = conversation_store.create_conversation(title="earliest")
    conversation_store.set_external_session_id(earliest.id, "sid-dupe")

    with recorded_statements(
        engines=[conversation_store._conv_engine, conversation_store._engine]
    ) as statements:
        found = conversation_store.find_conversation_by_external_session_id("sid-dupe")
    assert found is not None
    assert found.id == earliest.id
    # Every duplicate hydrates through one batched conversation-row read.
    assert len([s for s in statements if re.search(r"\bFROM conversations\b", s)]) == 1


def test_bounded_find_conversation_by_external_session_id_keyset_pages_and_chunks_hydration(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Bounded external-session lookup keyset-pages at 500, chunks label-free candidate hydration,
    and pages only the single winner's labels in independent transactions."""
    from sqlalchemy import create_engine as sa_create_engine
    from sqlalchemy import insert as sa_insert
    from sqlalchemy.pool import QueuePool

    from omnigent.db.db_models import (
        SqlConversation,
        SqlConversationLabel,
        SqlConversationMetadata,
        workspace_scope,
    )
    from omnigent.db.utils import shared_read_scope
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    # Seed 520 duplicate rows at REAL 500-row production page size (500 + 20) and 200-id hydrate
    # chunks (200 + 200 + 100 + 20) with a strictly older winner on PAGE TWO (many_ids[510]),
    # plus exact-500 boundary with an earliest timestamp tie (proving min(id) tie-breaking),
    # an orphan metadata row, heavy labels (> 500) on the winner, labels on losers, and ws 7.
    ext_many = "ext-many-dupes"
    ext_exact = "ext-exact-500"
    many_ids = [f"{idx + 1:032x}" for idx in range(520)]
    exact_ids = [f"{10_000 + idx:032x}" for idx in range(500)]
    orphan_id = f"{99_999:032x}"
    page2_winner = many_ids[510]
    tie_a, tie_b = exact_ids[10], exact_ids[490]

    conv_rows = [
        {
            "workspace_id": 0,
            "id": cid,
            "root_conversation_id": cid,
            "created_at": 400 if cid == page2_winner else 1_000 + idx,
            "updated_at": 1_000 + idx,
            "title": f"m-{idx}",
            "next_position": 0,
            "archived": False,
        }
        for idx, cid in enumerate(many_ids)
    ] + [
        {
            "workspace_id": 0,
            "id": cid,
            "root_conversation_id": cid,
            "created_at": 500 if cid in (tie_a, tie_b) else 2_000 + (500 - idx),
            "updated_at": 2_000,
            "title": f"e-{idx}",
            "next_position": 0,
            "archived": False,
        }
        for idx, cid in enumerate(exact_ids)
    ]
    meta_rows = (
        [
            {"workspace_id": 0, "id": cid, "kind": 1, "external_session_id": ext_many}
            for cid in many_ids
        ]
        + [{"workspace_id": 0, "id": orphan_id, "kind": 1, "external_session_id": ext_many}]
        + [
            {"workspace_id": 0, "id": cid, "kind": 1, "external_session_id": ext_exact}
            for cid in exact_ids
        ]
        + [
            {
                "workspace_id": 7,
                "id": f"{88_888:032x}",
                "kind": 1,
                "external_session_id": ext_many,
            }
        ]
    )
    # 600 ordinary labels on page2_winner (> 500 label page size) plus receipt/recovery labels
    # (filtered out) and labels on a losing page-1 candidate (must never be read by flag ON).
    winner_expected_labels = {
        **{f"a_lbl_{idx:04d}": f"va-{idx}" for idx in range(520)},
        **{f"z_lbl_{idx:04d}": f"vz-{idx}" for idx in range(80)},
    }
    label_rows = (
        [
            {
                "workspace_id": 0,
                "conversation_id": page2_winner,
                "key": k,
                "value": v,
                "updated_at": 1,
            }
            for k, v in winner_expected_labels.items()
        ]
        + [
            {
                "workspace_id": 0,
                "conversation_id": page2_winner,
                "key": f"{store_mod.RECEIPT_LABEL_PREFIX}r1",
                "value": "ignored-receipt",
                "updated_at": 1,
            },
            {
                "workspace_id": 0,
                "conversation_id": page2_winner,
                "key": f"{store_mod.RECOVERY_LABEL_PREFIX}k1",
                "value": "ignored-recovery",
                "updated_at": 1,
            },
        ]
        + [
            {
                "workspace_id": 0,
                "conversation_id": many_ids[0],
                "key": f"loser_{idx:03d}",
                "value": "unused",
                "updated_at": 1,
            }
            for idx in range(10)
        ]
    )
    with conversation_store._conv_engine.begin() as conn:
        for start in range(0, len(conv_rows), 500):
            conn.execute(sa_insert(SqlConversation), conv_rows[start : start + 500])
        for start in range(0, len(label_rows), 500):
            conn.execute(sa_insert(SqlConversationLabel), label_rows[start : start + 500])
    with conversation_store._engine.begin() as conn:
        for start in range(0, len(meta_rows), 500):
            conn.execute(sa_insert(SqlConversationMetadata), meta_rows[start : start + 500])

    def _capture(
        fn: Any,
    ) -> tuple[
        Any,
        list[tuple[str, Any]],
        list[tuple[str, Any]],
        list[tuple[str, Any]],
        list[str],
    ]:
        meta_stmts: list[tuple[str, Any]] = []
        conv_stmts: list[tuple[str, Any]] = []
        label_stmts: list[tuple[str, Any]] = []
        label_txns: list[str] = []
        engines = list(
            dict.fromkeys([conversation_store._engine, conversation_store._conv_engine])
        )

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            if "FROM omnigent_conversation_metadata" in stmt and "external_session_id =" in stmt:
                meta_stmts.append((stmt, params))
            if "FROM conversations" in stmt and "conversations.id IN (" in stmt:
                conv_stmts.append((stmt, params))
            if "FROM conversation_labels" in stmt:
                label_stmts.append((stmt, params))

        def _on_begin(_conn: Any) -> None:
            label_txns.append("begin")

        def _on_end(_conn: Any) -> None:
            label_txns.append("end")

        for eng in engines:
            event.listen(eng, "before_cursor_execute", _on_exec)
        event.listen(conversation_store._conv_engine, "begin", _on_begin)
        event.listen(conversation_store._conv_engine, "rollback", _on_end)
        event.listen(conversation_store._conv_engine, "commit", _on_end)
        try:
            res = fn()
        finally:
            for eng in engines:
                event.remove(eng, "before_cursor_execute", _on_exec)
            event.remove(conversation_store._conv_engine, "begin", _on_begin)
            event.remove(conversation_store._conv_engine, "rollback", _on_end)
            event.remove(conversation_store._conv_engine, "commit", _on_end)
        return res, meta_stmts, conv_stmts, label_stmts, label_txns

    with serving_features(set()) as active:
        for probe in ("ext-absent", ext_many, ext_exact):
            active.discard(Feature.BOUNDED_STORE_READS)
            off_res, off_meta, _, _, _ = _capture(
                lambda probe=probe: conversation_store.find_conversation_by_external_session_id(
                    probe
                )
            )
            active.add(Feature.BOUNDED_STORE_READS)
            on_res, on_meta, on_convs, on_labels, _ = _capture(
                lambda probe=probe: conversation_store.find_conversation_by_external_session_id(
                    probe
                )
            )
            assert on_res == off_res, probe
            assert len(off_meta) == 1 and "LIMIT" not in off_meta[0][0]
            assert "FORCE INDEX" not in off_meta[0][0]
            if probe == "ext-absent":
                assert on_res is None and len(on_meta) == 1 and on_convs == [] and on_labels == []
            elif probe == ext_many:
                # 521 metadata rows (520 + 1 orphan) -> 2 metadata pages (500 + 21);
                # page-2 candidate page2_winner is strictly older than all page-1 rows;
                # candidate hydration skips labels, then winner's 600 labels page at 500.
                assert on_res is not None and on_res.id == page2_winner
                assert on_res.labels == winner_expected_labels
                assert len(on_meta) == 2 and len(on_convs) == 4
                assert [len(p) - 1 for _, p in on_convs] == [200, 200, 100, 21]
                # 520 'a_lbl_*' labels (2 pages: 500+20) + 80 'z_lbl_*' (1 page) = 3 pages.
                assert len(on_labels) == 3
                for stmt, params in on_labels:
                    assert "UNION ALL" not in stmt
                    assert "conversation_id IN (" not in stmt
                    assert _extract_sql_limits(stmt, params) == [500]
                    if conversation_store._conv_engine.dialect.name == "mysql":
                        assert "FORCE INDEX (PRIMARY)" in stmt
            else:
                # Exact 500 rows -> 2 metadata pages (500 + 0 tail); equal tie picks min(id).
                assert on_res is not None and on_res.id == min(tie_a, tie_b)
                assert len(on_meta) == 2
                assert len(on_labels) == 2  # 2 empty ordinary label range probes for the winner
            for idx, (stmt, params) in enumerate(on_meta):
                assert "ORDER BY omnigent_conversation_metadata.id" in stmt
                assert _extract_sql_limits(stmt, params) == [500]
                if idx > 0:
                    assert ">" in stmt
                if conversation_store._engine.dialect.name == "mysql":
                    assert "FORCE INDEX (ix_conversation_metadata_external_session_id)" in stmt

        with workspace_scope(7):
            active.add(Feature.BOUNDED_STORE_READS)
            assert conversation_store.find_conversation_by_external_session_id(ext_exact) is None

        # Simulated Cloudflare D1 hydration boundary on SQLite: every SELECT stays <= 100 binds
        # and returns the exact winner with all 600 labels intact.
        if conversation_store._engine.dialect.name == "sqlite":
            with (
                monkeypatch.context() as d1_mp,
                _capture_sql_with_params(conversation_store._conv_engine) as d1_stmts,
            ):
                d1_mp.setattr(conversation_store._conv_engine.dialect, "name", "cloudflare_d1")
                d1_res = conversation_store.find_conversation_by_external_session_id(ext_many)
            assert d1_res is not None and d1_res.id == page2_winner
            assert d1_res.labels == winner_expected_labels
            d1_conv_reads = [
                (s, p)
                for s, p in d1_stmts
                if "FROM conversations" in s and "conversations.id IN (" in s
            ]
            assert len(d1_conv_reads) == 7  # 500 -> 99*5 + 5 = 6 chunks, + 21 -> 1 chunk
            assert all(
                len(p) <= 100
                for s, p in d1_stmts
                if s.lstrip().upper().startswith(("SELECT", "(SELECT"))
            )

        # Finite-pool regression: configure pool_size=1, max_overflow=0 BEFORE constructing the
        # store so production __init__ wires all session makers unmodified, and observe
        # independent page transactions inside a warmed shared_read_scope().
        finite_db = tmp_path / "finite_ext_session.db"
        SqlAlchemyConversationStore(f"sqlite:///{finite_db}")
        finite_engine = sa_create_engine(
            f"sqlite:///{finite_db}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1,
        )
        try:
            with monkeypatch.context() as pool_mp:
                pool_mp.setattr(
                    store_mod, "get_or_create_engine", lambda *_a, **_kw: finite_engine
                )
                pool_mp.setattr(
                    store_mod,
                    "get_or_create_conversation_engine",
                    lambda *_a, **_kw: finite_engine,
                )
                finite_store = SqlAlchemyConversationStore(
                    f"sqlite:///{finite_db}", schema_policy="none"
                )
            with finite_engine.begin() as conn:
                conn.execute(sa_insert(SqlConversation), conv_rows[520:])
                conn.execute(sa_insert(SqlConversationMetadata), meta_rows[521:-1])
            pool_txns: list[str] = []

            def _on_p_begin(_conn: Any) -> None:
                pool_txns.append("begin")

            def _on_p_end(_conn: Any) -> None:
                pool_txns.append("end")

            with shared_read_scope():
                assert finite_store.get_conversation(exact_ids[0]) is not None
                event.listen(finite_engine, "begin", _on_p_begin)
                event.listen(finite_engine, "rollback", _on_p_end)
                event.listen(finite_engine, "commit", _on_p_end)
                try:
                    f_res = finite_store.find_conversation_by_external_session_id(ext_exact)
                finally:
                    event.remove(finite_engine, "begin", _on_p_begin)
                    event.remove(finite_engine, "rollback", _on_p_end)
                    event.remove(finite_engine, "commit", _on_p_end)
                assert f_res is not None and f_res.id == min(tie_a, tie_b)
                assert finite_store.get_conversation(exact_ids[0]) is not None
            # Ambient shared read ends first, followed by isolated transactions (no nesting).
            assert pool_txns[0] == "end" and pool_txns.count("begin") >= 5
        finally:
            finite_engine.dispose()


def test_set_external_session_id_rejects_overwrite_with_different_value(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Attempting to overwrite an existing value raises ValueError.

    A divergent write signals a real bug (the bridge captured a
    different Claude session id than was previously recorded). The
    store surfaces it loudly so the route can return 400 instead of
    silently destroying the prior mapping.
    """
    conv = conversation_store.create_conversation()
    conversation_store.set_external_session_id(conv.id, "sid-1")
    with pytest.raises(ValueError, match="already has external_session_id"):
        conversation_store.set_external_session_id(conv.id, "sid-2")
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    # First-writer-wins — the rejected second call must not have
    # mutated the row. If this assertion fails, the store silently
    # overwrote on conflict (the very bug the ValueError exists to
    # prevent).
    assert fetched.external_session_id == "sid-1"


def test_set_external_session_id_missing_conversation_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    Writing to a nonexistent conversation raises ConversationNotFoundError.

    Mirrors replace_runner_id / clear_runner_id — the public PATCH
    routes translate this into a 404, so silently no-oping here would
    let the route return 200 for a write that never happened.
    """
    from omnigent.stores.conversation_store import ConversationNotFoundError

    with pytest.raises(ConversationNotFoundError):
        conversation_store.set_external_session_id(
            "1d0b12236c77f69f5073a53583de1a3f",
            "sid-1",
        )


# ── Fork conversation ────────────────────────────────


def test_fork_conversation_copies_items(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Fork creates a new conversation with deep-copied items.

    Items in the fork must have fresh IDs but identical data. The
    source conversation must be untouched — no items removed or
    mutated.
    """
    agent_store.create(
        agent_id="971f31bb0aac3f2d93931ee788150527",
        name="fork-test",
        bundle_location="971f31bb0aac3f2d93931ee788150527/fakehash",
    )
    source = conversation_store.create_conversation(
        agent_id="971f31bb0aac3f2d93931ee788150527",
        title="Original",
    )
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Hello"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "Hi there!"}],
                    agent="test-agent",
                ),
            ),
        ],
    )

    fork = conversation_store.fork_conversation(source.id, title="My Fork")

    # The fork is a new conversation with a different ID.
    assert fork.id != source.id
    assert len(fork.id) == 32
    assert fork.title == "My Fork"
    # Agent binding is copied from the source.
    assert fork.agent_id == "971f31bb0aac3f2d93931ee788150527"

    # Items are deep-copied — same count, different IDs, same data.
    fork_items = conversation_store.list_items(fork.id)
    source_items = conversation_store.list_items(source.id)
    # Both conversations have 2 items.
    assert len(fork_items.data) == 2, (
        f"Fork should have 2 items (same as source), got {len(fork_items.data)}"
    )
    assert len(source_items.data) == 2, (
        f"Source should still have 2 items after fork, got {len(source_items.data)}"
    )

    for src_item, fork_item in zip(source_items.data, fork_items.data, strict=True):
        # IDs must differ (fresh generation).
        assert fork_item.id != src_item.id, "Fork item IDs must be fresh, not reused from source"
        # Type and response_id are preserved.
        assert fork_item.type == src_item.type
        assert fork_item.response_id == src_item.response_id
        # Data content is identical.
        assert fork_item.data == src_item.data


@pytest.mark.parametrize("last_error_code", ["workspace_missing", "runner_disconnected"])
def test_fork_marks_source_workspace_failures_as_notices(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    last_error_code: str,
) -> None:
    """A new unbound fork leaves the source's missing-workspace diagnosis behind."""
    host_id = "1" * 32
    _register_host(db_uri, host_id)
    source = conversation_store.create_conversation(
        workspace="/missing-workspace", host_id=host_id, runner_id="source-runner"
    )
    source_labels = {
        "omnigent.last_task_error_code": last_error_code,
        "omnigent.last_task_error_message": "Source launch failed",
        "omnigent.last_task_error_item_id": "source-error",
        "omnigent.last_task_error_title": "Source failure",
        "kept": "yes",
    }
    conversation_store.set_labels(source.id, source_labels)
    missing = NewConversationItem(
        type="error",
        response_id="failed_launch",
        data=ErrorData(
            source="execution",
            code="workspace_missing",
            message="workspace path does not exist: /missing-workspace",
            title="Workspace missing",
            cause="The source working directory was deleted.",
            remediation="Restore the original directory.",
        ),
    )
    source_items = conversation_store.append(
        source.id,
        [
            _user_message("Earlier context", "earlier"),
            NewConversationItem(
                type="error",
                response_id="earlier",
                data=ErrorData(source="llm", code="rate_limit_exceeded", message="Retry later"),
            ),
            missing,
            _user_message("Please continue", "failed_launch"),
            missing,
        ],
    )
    calls = _count_encode_hooks(conversation_store, monkeypatch)

    fork = conversation_store.fork_conversation(source.id)

    assert calls == {"item": 0, "batch": 1, "decode_batch": 1}
    assert fork.workspace is None and fork.host_id is None and fork.runner_id is None
    assert fork.labels["kept"] == "yes"
    if last_error_code == "workspace_missing":
        assert not any(key.startswith("omnigent.last_task_error_") for key in fork.labels)
    else:
        assert all(fork.labels[key] == value for key, value in source_labels.items())
    fork_items = conversation_store.list_items(fork.id).data
    for original_item, fork_item in zip(source_items, fork_items, strict=True):
        assert original_item.id != fork_item.id
        assert original_item.response_id == fork_item.response_id
        if original_item.data == missing.data:
            assert isinstance(fork_item.data, ErrorData)
            assert fork_item.data.code == "source_workspace_missing"
            assert fork_item.data.level == "info"
            assert fork_item.data.title == "The original session’s workspace was unavailable."
            assert fork_item.data.message == missing.data.message
            assert fork_item.data.cause is None and fork_item.data.remediation is None
        else:
            assert fork_item.data == original_item.data
    assert _stored_positions(conversation_store, fork.id) == list(range(5))
    assert conversation_store.list_items(source.id).data == source_items
    original = conversation_store.get_conversation(source.id)
    assert original is not None
    assert original.workspace == "/missing-workspace" and original.host_id == host_id
    # The source's own latest item is still a fault; its fork drops the label.
    assert original.labels == {
        **source_labels,
        LATEST_ACTIVITY_ERROR_LABEL_KEY: "error",
        LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY: "failed_launch",
    }
    assert LATEST_ACTIVITY_ERROR_LABEL_KEY not in fork.labels
    assert LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY not in fork.labels
    _grant_search_access(db_uri, fork.id, source.id)
    assert (
        len(
            conversation_store.search(
                "source_workspace_missing", conversation_id=fork.id, accessible_by=_SEARCHER
            )
        )
        == 2
    )
    assert conversation_store.search(
        "Workspace", conversation_id=source.id, accessible_by=_SEARCHER
    )
    assert (
        conversation_store.search(
            "source_workspace_missing", conversation_id=source.id, accessible_by=_SEARCHER
        )
        == []
    )

    [new_failure] = conversation_store.append(fork.id, [missing])
    assert conversation_store.list_items(fork.id).data[-1] == new_failure
    assert isinstance(new_failure.data, ErrorData)
    assert new_failure.data.code == "workspace_missing" and new_failure.data.level is None
    assert _stored_positions(conversation_store, fork.id) == list(range(6))


@pytest.mark.parametrize("has_prior_item", [False, True])
def test_fork_preserves_compaction_boundary_at_workspace_error(
    conversation_store: SqlAlchemyConversationStore,
    has_prior_item: bool,
) -> None:
    """A historical workspace notice keeps later, unsummarized messages after its cursor."""
    source = conversation_store.create_conversation()
    if has_prior_item:
        conversation_store.append(source.id, [_user_message("Earlier context", "earlier")])
    [boundary] = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="error",
                response_id="failed_launch",
                data=ErrorData(
                    source="execution", code="workspace_missing", message="Directory missing"
                ),
            ),
        ],
    )
    conversation_store.append(
        source.id,
        [
            _user_message("Intervening message", "between"),
            NewConversationItem(
                type="compaction",
                response_id="compacted",
                data=CompactionData(
                    summary="Prior context", last_item_id=boundary.id, token_count=3
                ),
            ),
            _user_message("Continue", "latest"),
        ],
    )
    original_items = conversation_store.list_items(source.id).data

    fork = conversation_store.fork_conversation(source.id)

    items = conversation_store.list_items(fork.id).data
    compaction = next(item for item in items if item.type == "compaction")
    assert isinstance(compaction.data, CompactionData)
    fork_boundary = next(item for item in items if item.type == "error")
    assert compaction.data.last_item_id == fork_boundary.id
    assert isinstance(fork_boundary.data, ErrorData)
    assert fork_boundary.data.code == "source_workspace_missing"
    recent_items = conversation_store.list_items(fork.id, after=compaction.data.last_item_id).data
    assert [
        item.data.content[0]["text"] for item in recent_items if isinstance(item.data, MessageData)
    ] == ["Intervening message", "Continue"]
    assert conversation_store.list_items(source.id).data == original_items


def test_fork_remaps_attachments_in_compaction_snapshot(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork's replay snapshot must use its own file rows, like ordinary messages."""
    source = conversation_store.create_conversation()
    boundary = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="response-example",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Read"}]),
            )
        ],
    )[0]
    snapshot = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_image", "file_id": "source-image", "filename": "image.png"},
                {"type": "input_file", "file_id": "source-file", "filename": "notes.txt"},
                {"type": "input_file", "file_id": "missing-file"},
                {"type": "input_text", "text": "source-image"},
            ],
        }
    ]
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="compaction",
                response_id="response-example",
                data=CompactionData(
                    summary="Read the attachments",
                    last_item_id=boundary.id,
                    token_count=10,
                    compacted_messages=snapshot,
                ),
            )
        ],
    )

    fork = conversation_store.fork_conversation(
        source.id,
        file_id_map={"source-image": "fork-image", "source-file": "fork-file"},
    )

    fork_items = conversation_store.list_items(fork.id, order="asc").data
    compaction = fork_items[1].data
    assert isinstance(compaction, CompactionData)
    assert compaction.last_item_id == fork_items[0].id
    assert compaction.compacted_messages is not None
    assert compaction.compacted_messages[0]["content"] == [
        {"type": "input_image", "file_id": "fork-image", "filename": "image.png"},
        {"type": "input_file", "file_id": "fork-file", "filename": "notes.txt"},
        {"type": "input_file", "file_id": "missing-file"},
        {"type": "input_text", "text": "source-image"},
    ]
    source_compaction = conversation_store.list_items(source.id, type="compaction").data[0].data
    assert isinstance(source_compaction, CompactionData)
    assert source_compaction.compacted_messages == snapshot


def test_fork_conversation_remaps_file_references(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A fork given a file-id map rewrites copied file references to it.

    Attachment blocks and file resource events referencing a mapped id
    must point at the fork's own file copy; unmapped ids, non-file
    resource events, and the source's items stay untouched.
    """
    agent_store.create(
        agent_id="971f31bb0aac3f2d93931ee788150527",
        name="fork-test",
        bundle_location="971f31bb0aac3f2d93931ee788150527/fakehash",
    )
    source = conversation_store.create_conversation(
        agent_id="971f31bb0aac3f2d93931ee788150527",
        title="Original",
    )
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="resource_event",
                response_id="resp_001",
                data=ResourceEventData(
                    event_type="session.resource.created",
                    resource_id="file_mapped",
                    resource_type="file",
                    resource={
                        "id": "file_mapped",
                        "object": "session.resource",
                        "type": "file",
                        "session_id": source.id,
                        "name": "photo.png",
                    },
                ),
            ),
            NewConversationItem(
                type="resource_event",
                response_id="resp_001",
                data=ResourceEventData(
                    event_type="session.resource.created",
                    resource_id="terminal_bash_s1",
                    resource_type="terminal",
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(
                    role="user",
                    content=[
                        {"type": "input_text", "text": "What is in this image?"},
                        {
                            "type": "input_image",
                            "file_id": "file_mapped",
                            "filename": "photo.png",
                        },
                        {"type": "input_file", "file_id": "file_unmapped"},
                    ],
                ),
            ),
        ],
    )

    fork = conversation_store.fork_conversation(
        source.id,
        file_id_map={"file_mapped": "file_fork_copy"},
    )

    fork_items = {item.type: item for item in conversation_store.list_items(fork.id).data}
    file_event = next(
        item.data
        for item in conversation_store.list_items(fork.id).data
        if isinstance(item.data, ResourceEventData) and item.data.resource_type == "file"
    )
    terminal_event = next(
        item.data
        for item in conversation_store.list_items(fork.id).data
        if isinstance(item.data, ResourceEventData) and item.data.resource_type == "terminal"
    )
    message = fork_items["message"].data
    assert isinstance(message, MessageData)

    # The mapped attachment block points at the fork's copy; unmapped
    # blocks keep their (possibly dangling) source reference.
    blocks = {block["type"]: block for block in message.content if isinstance(block, dict)}
    assert blocks["input_image"]["file_id"] == "file_fork_copy"
    assert blocks["input_image"]["filename"] == "photo.png"
    assert blocks["input_file"]["file_id"] == "file_unmapped"

    # The file resource event follows the copy — including the embedded
    # resource object's identity — while the terminal event is untouched.
    assert file_event.resource_id == "file_fork_copy"
    assert file_event.resource is not None
    assert file_event.resource["id"] == "file_fork_copy"
    assert file_event.resource["session_id"] == fork.id
    assert file_event.resource["name"] == "photo.png"
    assert terminal_event.resource_id == "terminal_bash_s1"

    # The source conversation's items are untouched.
    source_message = next(
        item.data
        for item in conversation_store.list_items(source.id).data
        if item.type == "message"
    )
    assert isinstance(source_message, MessageData)
    source_blocks = {
        block["type"]: block for block in source_message.content if isinstance(block, dict)
    }
    assert source_blocks["input_image"]["file_id"] == "file_mapped"


@pytest.mark.parametrize("item_count", [0, 1, 129])
@pytest.mark.parametrize("workspace_id", [0, 42])
def test_fork_batches_item_inserts(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    item_count: int,
    workspace_id: int,
) -> None:
    """Copied rows must ride chunked multi-row INSERTs, never one statement per row."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod
    from omnigent.db.db_models import SqlConversationItem, workspace_scope

    dialect_name = conversation_store._conv_engine.dialect.name
    column_count = len(SqlConversationItem.__table__.columns)

    @contextmanager
    def recorded_item_inserts() -> Iterator[list[bool]]:
        insert_calls: list[bool] = []

        def record_insert(conn, cursor, statement, parameters, hook_ctx, executemany):
            if (
                hook_ctx.isinsert
                and hook_ctx.compiled.statement.table.name == "conversation_items"
            ):
                insert_calls.append(executemany)

        event.listen(conversation_store._conv_engine, "before_cursor_execute", record_insert)
        try:
            yield insert_calls
        finally:
            event.remove(conversation_store._conv_engine, "before_cursor_execute", record_insert)

    with workspace_scope(workspace_id):
        source = conversation_store.create_conversation()
        source_items = conversation_store.append(
            source.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"response-{index}",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": f"item {index}"}]
                    ),
                )
                for index in range(item_count)
            ],
        )
        with recorded_item_inserts() as insert_calls:
            fork = conversation_store.fork_conversation(source.id)

        # Chunked multi-row VALUES statements: ceil(N / chunk) statements,
        # none through the executemany path. The chunk size follows the
        # dialect's bound-parameter ceiling.
        chunk_rows = store_mod._bulk_insert_max_rows(dialect_name, column_count)
        expected_statements = (item_count + chunk_rows - 1) // chunk_rows
        assert len(insert_calls) == expected_statements
        assert not any(insert_calls)
        copied = conversation_store.list_items(fork.id, limit=1000).data
        assert [item.data for item in copied] == [item.data for item in source_items]
        assert [item.response_id for item in copied] == [item.response_id for item in source_items]
        assert len({item.id for item in copied}) == item_count
        assert not {item.id for item in copied}.intersection(item.id for item in source_items)
        assert conversation_store.list_items(source.id, limit=1000).data == source_items

        if item_count >= 3:
            # Force two-row chunks to exercise the bind-limit boundary.
            monkeypatch.setattr(store_mod, "_SQLITE_MAX_BOUND_PARAMETERS", 30)
            with recorded_item_inserts() as forced_calls:
                forced_fork = conversation_store.fork_conversation(source.id)
            forced_rows = store_mod._bulk_insert_max_rows(dialect_name, column_count)
            assert 1 < forced_rows < chunk_rows
            expected_forced = (item_count + forced_rows - 1) // forced_rows
            assert len(forced_calls) == expected_forced
            assert not any(forced_calls)
            assert (
                len(conversation_store.list_items(forced_fork.id, limit=1000).data) == item_count
            )

    with workspace_scope(workspace_id + 1):
        assert conversation_store.list_items(fork.id).data == []


@pytest.mark.parametrize("driver", ["pymysql", "mysqldb", "pysqlite"])
def test_fork_streams_history_read_only_under_mysqlclient(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    driver: str,
) -> None:
    """Only mysqlclient's fork history read opts into a streaming cursor."""
    from omnigent.db.db_models import workspace_scope

    @contextmanager
    def recorded_history_reads() -> Iterator[list[bool]]:
        stream_flags: list[bool] = []

        def record_read(conn, cursor, statement, parameters, hook_ctx, executemany):
            if (
                statement.lstrip().upper().startswith("SELECT")
                and "ORDER BY conversation_items.position" in statement
            ):
                stream_flags.append(bool(hook_ctx.execution_options.get("stream_results")))

        event.listen(conversation_store._conv_engine, "before_cursor_execute", record_read)
        try:
            yield stream_flags
        finally:
            event.remove(conversation_store._conv_engine, "before_cursor_execute", record_read)

    monkeypatch.setattr(conversation_store._conv_engine.dialect, "driver", driver)
    with workspace_scope(42):
        source = conversation_store.create_conversation()
        source_items = conversation_store.append(
            source.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"response-{index}",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": f"item {index}"}]
                    ),
                )
                for index in range(2)
            ],
        )
        with recorded_history_reads() as stream_flags:
            fork = conversation_store.fork_conversation(source.id)

        assert stream_flags == [driver == "mysqldb"]
        copied = conversation_store.list_items(fork.id, limit=1000).data
        assert [item.data for item in copied] == [item.data for item in source_items]
        assert [item.response_id for item in copied] == [item.response_id for item in source_items]


def test_bulk_insert_bind_budget_per_dialect() -> None:
    """The bind budget tracks the dialect's per-query ceiling."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod
    from omnigent.db.db_models import SqlConversationItem

    columns = len(SqlConversationItem.__table__.columns)
    # Cloudflare D1 caps a query at 100 bound parameters: a 10-column table
    # fits 10 rows per statement, an 11-column one only 9.
    assert store_mod._bulk_insert_max_rows("cloudflare_d1", 10) == 10
    assert store_mod._bulk_insert_max_rows("cloudflare_d1", 11) == 9
    # SQLite's 999-variable floor (MySQL allows 65535): ~90 rows per statement.
    assert store_mod._bulk_insert_max_rows("sqlite", columns) == 999 // columns
    assert store_mod._bulk_insert_max_rows("mysql", columns) == 999 // columns


def test_estimated_row_bytes_counts_every_bound_value_and_escaping() -> None:
    """The row estimate covers all bound columns, UTF-8 growth and escaping."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    overhead = store_mod._BULK_VALUE_OVERHEAD_BYTES
    headroom = store_mod._BULK_VALUE_ESCAPE_HEADROOM
    # Every bound value counts, not just the payload column: binary ids get
    # escape headroom too, and non-text values get the flat constant.
    row = {
        "conversation_id": b"\x01" * 16,
        "data": "\\" * 100,
        "search_text": "\\" * 100,
        "position": 3,
    }
    assert (
        store_mod._estimated_row_bytes(row)
        == (headroom * 16 + overhead) + 2 * (headroom * 100 + overhead) + overhead
    )
    # Independently require enough space for worst-case escaped values; a
    # lowered escape multiplier fails this even if the equality above were
    # updated to match it.
    assert store_mod._estimated_row_bytes(row) >= 2 * (16 + 100 + 100)
    # Text is measured in UTF-8 bytes, so a multi-byte payload estimates
    # larger than its character count.
    assert store_mod._estimated_row_bytes({"search_text": "é" * 10}) == headroom * 20 + overhead
    assert store_mod._estimated_row_bytes({"search_text": "é" * 10}) >= 20


def test_bulk_insert_budget_bytes_dialect_aware() -> None:
    """Non-MySQL dialects keep the static packet budget; MySQL reads the server."""

    class _StubSession:
        """Minimal session stub answering the server-variable query once."""

        def __init__(self, max_packet: int):
            self.max_packet = max_packet
            self.executions = 0

        def execute(self, statement):
            assert str(statement) == "SELECT @@max_allowed_packet"
            self.executions += 1
            return type("Result", (), {"scalar_one": lambda _: self.max_packet})()

    class _RefusingSession:
        """Session stub: non-MySQL dialects must not query the server at all."""

        def execute(self, statement):
            raise AssertionError(f"non-MySQL dialect must not run queries: {statement}")

    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    # The budget must follow this connection's max_allowed_packet, not a
    # compiled-in server default, reading it once per fork.
    for max_packet, expected in (
        (4 * 1024 * 1024, 2 * 1024 * 1024),
        (64 * 1024 * 1024, 32 * 1024 * 1024),
    ):
        session = _StubSession(max_packet)
        assert store_mod._bulk_insert_budget_bytes(session, "mysql") == expected
        assert session.executions == 1
    for dialect_name in ("sqlite", "cloudflare_d1", "postgresql"):
        assert (
            store_mod._bulk_insert_budget_bytes(_RefusingSession(), dialect_name)
            == store_mod._BULK_ITEM_INSERT_MAX_BYTES
        )


def test_fork_item_chunks_respect_byte_budget(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunks split on the byte budget, not just the bind ceiling; a row
    larger than the budget goes in a statement of its own and the copy
    stays intact."""

    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod
    from omnigent.db.db_models import SqlConversationItem

    column_count = len(SqlConversationItem.__table__.columns)
    bind_rows = store_mod._bulk_insert_max_rows(
        conversation_store._conv_engine.dialect.name, column_count
    )
    # Enough small rows to need several bind-sized chunks, one oversized row
    # no statement can share, and a budget that holds only a few small rows.
    small_text = "s" * 900
    oversized_text = "b" * 40_000
    budget = 16 * 1024
    monkeypatch.setattr(store_mod, "_bulk_insert_budget_bytes", lambda session, name: budget)

    source = conversation_store.create_conversation()
    source_items = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id=f"response-{index}",
                data=MessageData(
                    role="user",
                    content=[
                        {"type": "input_text", "text": small_text if index < 9 else oversized_text}
                    ],
                ),
            )
            for index in range(10)
        ],
    )

    statements: list[list[object]] = []

    def record_insert(conn, cursor, statement, parameters, hook_ctx, executemany):
        if hook_ctx.isinsert and hook_ctx.compiled.statement.table.name == "conversation_items":
            # Dialects hand the binds over positionally (SQLite) or as one
            # named-parameter dict per execution (MySQL); either way the
            # values carry the wire bytes to re-estimate.
            statements.append(
                list(parameters.values() if isinstance(parameters, dict) else parameters)
            )

    event.listen(conversation_store._conv_engine, "before_cursor_execute", record_insert)
    try:
        fork = conversation_store.fork_conversation(source.id)
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", record_insert)

    row_counts = [len(params) // column_count for params in statements]
    # The byte budget, not the bind ceiling, decided the chunks: with this
    # many small rows the bind ceiling alone would have kept them together.
    assert sum(row_counts) == len(source_items)
    assert len(statements) > (len(source_items) + bind_rows - 1) // bind_rows
    # Small rows still share statements under the budget — the split is
    # byte-driven grouping, not one row per statement.
    assert any(count > 1 for count in row_counts)
    # Every statement the oversized row does not occupy alone stays within
    # the budget, re-estimated from the actual bound values — the wire form
    # of each value, doubled for escaping, plus per-value overhead.
    oversized_statements = 0
    for params, rows_in_statement in zip(statements, row_counts, strict=True):
        estimate = sum(
            store_mod._BULK_VALUE_ESCAPE_HEADROOM
            * len(
                value.encode("utf-8", "surrogatepass") if isinstance(value, str) else bytes(value)
            )
            + store_mod._BULK_VALUE_OVERHEAD_BYTES
            if isinstance(value, (str, bytes, bytearray))
            else store_mod._BULK_VALUE_OVERHEAD_BYTES
            for value in params
        )
        if estimate > budget:
            # Only the oversized row may exceed the budget, alone.
            assert rows_in_statement == 1
            oversized_statements += 1
        else:
            assert rows_in_statement > 0
    assert oversized_statements == 1
    copied = conversation_store.list_items(fork.id, limit=1000).data
    assert [item.data for item in copied] == [item.data for item in source_items]


def test_fork_chunk_failure_rolls_back_partial_copy(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk INSERT failing mid-copy leaves no destination or partial items.

    The copy executes one multi-row INSERT per chunk, so earlier chunks may
    already be on the wire when a later one fails; the whole copy rides the
    single fork transaction, so nothing may survive the failure.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod
    from omnigent.db.db_models import SqlConversationItem

    columns = len(SqlConversationItem.__table__.columns)
    # Force small chunks: 5 items copy as 2+2+1, so the second statement
    # fails after the first has already executed.
    monkeypatch.setattr(store_mod, "_SQLITE_MAX_BOUND_PARAMETERS", 2 * columns)
    source = conversation_store.create_conversation()
    source_items = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id=f"response-{index}",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": f"item {index}"}]
                ),
            )
            for index in range(5)
        ],
    )

    def count_rows() -> tuple[int, int]:
        with conversation_store._conv_session_immediate("count_fork_rows") as session:
            return (
                session.execute(text("SELECT COUNT(*) FROM conversations")).scalar_one(),
                session.execute(text("SELECT COUNT(*) FROM conversation_items")).scalar_one(),
            )

    before = count_rows()

    item_inserts = 0

    def fail_second_chunk(conn, cursor, statement, parameters, hook_ctx, executemany):
        nonlocal item_inserts
        if hook_ctx.isinsert and hook_ctx.compiled.statement.table.name == "conversation_items":
            item_inserts += 1
            if item_inserts == 2:
                raise RuntimeError("second chunk fails")

    event.listen(conversation_store._conv_engine, "before_cursor_execute", fail_second_chunk)
    try:
        with pytest.raises(RuntimeError, match="second chunk fails"):
            conversation_store.fork_conversation(source.id)
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", fail_second_chunk)

    assert item_inserts == 2
    # Neither the destination conversation nor any partial items survive.
    assert count_rows() == before
    assert conversation_store.list_items(source.id, limit=1000).data == source_items


@pytest.mark.parametrize("up_to_response_id", [None, "resp_001", "resp_002"])
def test_fork_conversation_preserves_item_timestamps(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    up_to_response_id: str | None,
) -> None:
    """Copied history keeps its timing; the fork and new items use the current time."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    current_time = 1000
    monkeypatch.setattr(store_mod, "now_epoch", lambda: current_time)
    source = conversation_store.create_conversation()
    for index, created_at in enumerate((1010, 1116, 1210, 1252)):
        current_time = created_at
        conversation_store.append(
            source.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"resp_00{index // 2 + 1}",
                    data=MessageData(
                        role="assistant",
                        content=[{"type": "output_text", "text": f"Step {index}"}],
                        agent="test-agent",
                    ),
                )
            ],
        )

    source_items = conversation_store.list_items(source.id).data
    expected_count = 2 if up_to_response_id == "resp_001" else 4
    expected_timestamps = [item.created_at for item in source_items[:expected_count]]
    parent_id = source.id
    for fork_time in (2000, 3000):
        current_time = fork_time
        fork = conversation_store.fork_conversation(parent_id, up_to_response_id=up_to_response_id)
        assert fork.created_at == fork_time
        assert fork.updated_at == fork_time
        fork_items = conversation_store.list_items(fork.id).data
        assert [item.created_at for item in fork_items] == expected_timestamps
        assert fork_items[1].created_at - fork_items[0].created_at == 106
        parent_id = fork.id

    current_time = 4000
    [new_item] = conversation_store.append(
        parent_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_new",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "Continue"}]
                ),
            )
        ],
    )
    assert new_item.created_at == current_time
    assert conversation_store.list_items(source.id).data == source_items


def test_fork_remaps_compaction_boundary_to_copied_item(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork's compaction cursor must not keep an item ID from its source."""
    source = conversation_store.create_conversation()
    [boundary] = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "old"}]),
            )
        ],
    )
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="compaction",
                response_id="compact_001",
                data=CompactionData(
                    summary="The user said old.",
                    last_item_id=boundary.id,
                    token_count=6,
                ),
            )
        ],
    )
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_002",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "recent"}]),
            )
        ],
    )

    fork = conversation_store.fork_conversation(source.id)
    fork_items = conversation_store.list_items(fork.id).data
    fork_compaction = next(item for item in fork_items if item.type == "compaction")
    assert isinstance(fork_compaction.data, CompactionData)
    assert fork_compaction.data.last_item_id != boundary.id
    assert fork_compaction.data.last_item_id == fork_items[0].id


def _count_encode_hooks(
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, int]:
    """Replace *store*'s payload-transform hooks with counting identities.

    Models a deployment-shaped store where every hook call (per-item or
    batch) is one round-trip, so a test can pin how many round-trips an
    operation pays.

    :param store: The store instance to instrument.
    :param monkeypatch: Pytest monkeypatch for test-scoped patching.
    :returns: Mutable counters keyed ``"item"``/``"batch"``/``"decode_batch"``.
    """
    calls = {"item": 0, "batch": 0, "decode_batch": 0}

    def per_item_encode(data_json: str) -> str:
        calls["item"] += 1
        return data_json

    def batch_encode(data_jsons: list[str]) -> list[str]:
        calls["batch"] += 1
        return list(data_jsons)

    def batch_decode(stored: list[str]) -> list[str]:
        calls["decode_batch"] += 1
        return list(stored)

    monkeypatch.setattr(store, "_encode_item_data", per_item_encode)
    monkeypatch.setattr(store, "_encode_item_data_batch", batch_encode)
    monkeypatch.setattr(store, "_decode_item_data_batch", batch_decode)
    return calls


def test_fork_reuses_encoded_payloads_without_per_item_encode(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forking must not pay one encode round-trip per copied item.

    On a store whose payload encode is a per-call RPC (the documented
    batch-hook deployment), a per-item fan-out multiplies the user's
    blocked fork request by the item count. Non-compaction payloads never
    change on copy, so the fork must reuse the stored encoding verbatim:
    zero encode calls of either kind for a compaction-free source.
    """
    source = conversation_store.create_conversation()
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp_{index:03d}",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"turn {index}"}],
                ),
            )
            for index in range(5)
        ],
    )
    calls = _count_encode_hooks(conversation_store, monkeypatch)

    fork = conversation_store.fork_conversation(source.id)

    assert calls["item"] == 0, (
        f"fork paid {calls['item']} per-item encode round-trips; copied "
        f"payloads must reuse the source's stored encoding"
    )
    assert calls["batch"] == 0, (
        f"fork paid {calls['batch']} batch encode calls for a source with "
        f"no compaction items; nothing needed re-encoding"
    )
    assert calls["decode_batch"] == 0, (
        f"fork paid {calls['decode_batch']} batch decode calls for a source "
        f"with no compaction items; nothing needed decoding"
    )
    fork_items = conversation_store.list_items(fork.id).data
    source_items = conversation_store.list_items(source.id).data
    assert [item.data for item in fork_items] == [item.data for item in source_items]


def test_fork_reencodes_only_compaction_payloads_in_one_batch(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only compaction payloads (whose cursor is remapped) pay a re-encode,
    and they pay it as ONE batch decode + ONE batch encode — never one call
    per copied item."""
    source = conversation_store.create_conversation()
    [boundary] = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "old"}]),
            )
        ],
    )
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="compaction",
                response_id="compact_001",
                data=CompactionData(
                    summary="The user said old.",
                    last_item_id=boundary.id,
                    token_count=6,
                ),
            )
        ]
        + [
            NewConversationItem(
                type="message",
                response_id=f"resp_{index:03d}",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": f"turn {index}"}],
                ),
            )
            for index in range(2, 6)
        ],
    )
    calls = _count_encode_hooks(conversation_store, monkeypatch)

    fork = conversation_store.fork_conversation(source.id)

    assert calls["item"] == 0, (
        f"fork paid {calls['item']} per-item encode round-trips; compaction "
        f"re-encoding must go through the batch hook"
    )
    assert calls["batch"] == 1, (
        f"fork paid {calls['batch']} batch encode calls; the remapped "
        f"compaction payloads must be re-encoded in one batch"
    )
    assert calls["decode_batch"] == 1, (
        f"fork paid {calls['decode_batch']} batch decode calls; only the "
        f"compaction payloads need decoding, in one batch"
    )
    fork_items = conversation_store.list_items(fork.id).data
    fork_compaction = next(item for item in fork_items if item.type == "compaction")
    assert isinstance(fork_compaction.data, CompactionData)
    assert fork_compaction.data.last_item_id == fork_items[0].id


def test_fork_of_sub_agent_is_top_level(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Forking a sub-agent yields a top-level session, not another child.

    This is what promotes a sub-agent to a session of its own: ``kind``
    is derived from parent-nullness, so the fork only reaches the
    sidebar (and only survives its parent's deletion) if the copy has no
    parent and roots its own spawn tree. A fork that inherited the
    source's parent or root would stay buried in the parent's tree.
    """
    agent_store.create(
        agent_id="6b1cb0ab1a1c4b8f9ad4f0f6d5b0e3aa",
        name="promote-test",
        bundle_location="6b1cb0ab1a1c4b8f9ad4f0f6d5b0e3aa/fakehash",
    )
    parent = conversation_store.create_conversation(
        agent_id="6b1cb0ab1a1c4b8f9ad4f0f6d5b0e3aa",
        title="Parent",
    )
    child = conversation_store.create_conversation(
        agent_id="6b1cb0ab1a1c4b8f9ad4f0f6d5b0e3aa",
        kind="sub_agent",
        title="researcher:sub_001",
        parent_conversation_id=parent.id,
        sub_agent_name="researcher",
    )

    fork = conversation_store.fork_conversation(child.id, title="Promoted")

    assert fork.parent_conversation_id is None, (
        f"Promoted fork must have no parent, got {fork.parent_conversation_id!r}"
    )
    assert fork.root_conversation_id == fork.id, (
        f"Promoted fork must root its own tree, got {fork.root_conversation_id!r}"
    )
    assert fork.kind == "default", f"Promoted fork must not read as a sub-agent, got {fork.kind!r}"
    assert fork.sub_agent_name is None, (
        f"Promoted fork must shed the sub-agent name, got {fork.sub_agent_name!r}"
    )
    # The source stays where it was — promotion copies, it does not move.
    still_child = conversation_store.get_conversation(child.id)
    assert still_child is not None and still_child.parent_conversation_id == parent.id, (
        "Forking a sub-agent must leave the source in its parent's tree"
    )
    # The fork must not surface as a child of the old parent.
    child_ids = {
        conv.id
        for conv in conversation_store.list_conversations(
            kind="sub_agent", parent_conversation_id=parent.id
        ).data
    }
    assert fork.id not in child_ids, "Promoted fork must not appear in the parent's children"


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
def test_fork_conversation_files_into_project(
    request: pytest.FixtureRequest,
    store_fixture: str,
) -> None:
    """``project_id=`` files the fork; the default leaves it unfiled even
    when the source itself is filed (the route resolves ownership)."""
    from sqlalchemy import func, select

    from omnigent.db import current_query_name
    from omnigent.db.db_models import SqlConversationItem, SqlSessionJournalHead
    from omnigent.db.utils import _supports_fts5
    from omnigent.factory.file_lifecycle import FactoryFileLifecycle
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    conversation_store = request.getfixturevalue(store_fixture)
    project_id = "b" * 32
    projects = SqlAlchemyProjectStore(conversation_store.storage_location)
    lifecycle = FactoryFileLifecycle(
        SqlAlchemyFileStore(conversation_store.storage_location),
        conversation_store.storage_location,
    )
    projects.create(project_id, "Board", None)
    source = conversation_store.create_conversation(title="source")
    conversation_store.set_conversation_project(source.id, project_id)
    history = conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id=f"saved-response-{index}",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "Saved source history"}]
                ),
            )
            for index in range(101)
        ],
    )
    project_reads: list[tuple[str, str]] = []

    def record_project_read(execution):
        if execution.is_select:
            sql = str(execution.statement.compile(dialect=mysql.dialect()))
            if "FROM projects" in sql:
                project_reads.append((current_query_name() or "", sql))

    event.listen(Session, "do_orm_execute", record_project_read)
    try:
        filed_fork = conversation_store.fork_conversation(
            source.id, project_id=project_id, fence_project=True
        )
    finally:
        event.remove(Session, "do_orm_execute", record_project_read)
    assert [
        (operation.rsplit(".", 1)[-1], sql.endswith("FOR UPDATE"))
        for operation, sql in project_reads
    ] == [("fork_conversation", False), ("insert_fork_metadata", True)]
    assert filed_fork.project_id == project_id
    assert conversation_store.get_conversation(filed_fork.id).project_id == project_id
    unrelated = conversation_store.fork_conversation(source.id)
    assert unrelated.project_id is None
    unrelated_history = conversation_store.list_items(unrelated.id, limit=len(history)).data

    lifecycle.mark_project_deleting(project_id)
    for missing in (False, True):
        if missing:
            assert projects.delete(project_id, user_id=None)
        rejected_id = uuid.uuid4().hex
        with (
            recorded_statements(
                engines=[conversation_store._engine, conversation_store._conv_engine]
            ) as statements,
            pytest.raises(
                OmnigentError, match="Project not found" if missing else "deletion is in progress"
            ),
        ):
            conversation_store.fork_conversation(
                source.id, conversation_id=rejected_id, project_id=project_id, fence_project=True
            )
        assert not any(sql.startswith("INSERT") for sql in statements), statements
        assert conversation_store.get_conversation(rejected_id) is None
        with conversation_store._engine.connect() as connection:
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(SqlSessionJournalHead)
                    .where(SqlSessionJournalHead.conversation_id == rejected_id)
                )
                == 0
            )
        with conversation_store._conv_engine.connect() as connection:
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(SqlConversationItem)
                    .where(SqlConversationItem.conversation_id == rejected_id)
                )
                == 0
            )
        assert conversation_store.list_items(source.id, limit=len(history)).data == history

    for continue_source in (False, True):
        projects.create(project_id, "Board", None)
        raced = False

        def start_deletion(_connection, _cursor, _sql, *_args):
            nonlocal raced
            if not raced and (current_query_name() or "").endswith("insert_fork_metadata"):
                raced = True
                lifecycle.mark_project_deleting(project_id)

        event.listen(conversation_store._engine, "before_cursor_execute", start_deletion)
        try:
            fork = conversation_store.fork_conversation(
                source.id,
                project_id=project_id,
                continue_source=continue_source,
                fence_project=True,
            )
        finally:
            event.remove(conversation_store._engine, "before_cursor_execute", start_deletion)
        assert raced
        assert fork.project_id is None
        assert conversation_store.get_conversation(fork.id).project_id is None
        copied = conversation_store.list_items(fork.id, limit=len(history)).data
        assert [item.data for item in copied] == [item.data for item in history]
        assert conversation_store.list_items(source.id, limit=len(history)).data == history
        assert (
            conversation_store.list_items(unrelated.id, limit=len(history)).data
            == unrelated_history
        )
        with conversation_store._engine.connect() as connection:
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(SqlSessionJournalHead)
                    .where(SqlSessionJournalHead.conversation_id == fork.id)
                )
                == 1
            )
        with conversation_store._conv_engine.connect() as connection:
            for session_id, items in (
                (source.id, history),
                (unrelated.id, unrelated_history),
                (fork.id, copied),
            ):
                if not _supports_fts5(connection.dialect.name):
                    continue
                rows = connection.execute(
                    text(
                        "SELECT item_id, search_text FROM conversation_items_fts "
                        "WHERE conversation_id = :id"
                    ),
                    {"id": session_id},
                ).all()
                assert len(rows) == len(items)
                assert set(rows) == {(item.id, "Saved source history") for item in items}
        assert projects.delete(project_id, user_id=None)


def test_fork_copies_terminal_launch_args_by_default(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A same-agent fork inherits the source's launch args.

    A plain fork keeps the same CLI, so its launch flags stay valid and must
    carry over (e.g. a Claude Code fork keeps ``--permission-mode``).
    """
    source = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "auto"],
    )
    fork = conversation_store.fork_conversation(source.id)
    fetched = conversation_store.get_conversation(fork.id)
    assert fetched is not None
    assert fetched.terminal_launch_args == ["--permission-mode", "auto"]


def test_fork_override_terminal_launch_args_supersedes_copy(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An explicit launch-args override replaces the copied source args.

    The fork dialog's permission-mode picker sends its own
    ``terminal_launch_args``; the override must win over the same-agent copy,
    and an empty list must clear the source's flags entirely.
    """
    source = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "auto"],
    )
    picked = conversation_store.fork_conversation(
        source.id,
        override_terminal_launch_args=["--permission-mode", "plan"],
        override_terminal_launch_args_set=True,
    )
    fetched = conversation_store.get_conversation(picked.id)
    assert fetched is not None
    assert fetched.terminal_launch_args == ["--permission-mode", "plan"]

    cleared = conversation_store.fork_conversation(
        source.id,
        override_terminal_launch_args=[],
        override_terminal_launch_args_set=True,
    )
    fetched_cleared = conversation_store.get_conversation(cleared.id)
    assert fetched_cleared is not None
    assert fetched_cleared.terminal_launch_args == []


def test_fork_override_model_and_effort_supersede_inherit(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An explicit model/effort override wins over the source's copied values,
    and a cleared override (set-flag on, value None) resets to the agent
    default even on a same-agent fork that would otherwise copy them."""
    source = conversation_store.create_conversation()
    conversation_store.update_conversation(
        source.id, model_override="sonnet", reasoning_effort="low"
    )

    overridden = conversation_store.fork_conversation(
        source.id,
        override_model_override="opus",
        override_model_override_set=True,
        override_reasoning_effort="high",
        override_reasoning_effort_set=True,
    )
    fetched = conversation_store.get_conversation(overridden.id)
    assert fetched is not None
    assert fetched.model_override == "opus"
    assert fetched.reasoning_effort == "high"

    cleared = conversation_store.fork_conversation(
        source.id,
        override_model_override=None,
        override_model_override_set=True,
    )
    fetched_cleared = conversation_store.get_conversation(cleared.id)
    assert fetched_cleared is not None
    assert fetched_cleared.model_override is None
    # Effort NOT overridden ⇒ same-agent fork still copies the source's value.
    assert fetched_cleared.reasoning_effort == "low"


def test_fork_drops_terminal_launch_args_when_switching_agent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A CLI-switching fork must NOT inherit the source's launch args.

    Forking a Claude Code session onto ``pi`` carried the source's
    ``--permission-mode auto`` into the pi argv; pi rejects the unknown option
    and exits 1 at launch, surfacing as ``required_terminal_exited``. With
    ``copy_terminal_launch_args=False`` the fork starts with clean args so the
    new CLI launches with its own defaults.
    """
    source = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "auto"],
    )
    fork = conversation_store.fork_conversation(source.id, copy_terminal_launch_args=False)
    fetched = conversation_store.get_conversation(fork.id)
    assert fetched is not None
    assert fetched.terminal_launch_args is None


def test_fork_conversation_preserves_created_by(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Forking carries per-item actor attribution into the fork.

    Attribution history travels with the items; cloning the
    conversation does not blank out who authored each message.
    """
    agent_store.create(
        agent_id="3d56c2bb70655f419c942112eaa0e339",
        name="fork-attr",
        bundle_location="3d56c2bb70655f419c942112eaa0e339/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="3d56c2bb70655f419c942112eaa0e339")
    conversation_store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Hello"}],
                ),
                created_by="alice@example.com",
            ),
            NewConversationItem(
                type="message",
                response_id="resp_001",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "Hi!"}],
                    agent="test-agent",
                ),
            ),
        ],
    )

    fork = conversation_store.fork_conversation(source.id)
    fork_items = conversation_store.list_items(fork.id).data

    assert fork_items[0].created_by == "alice@example.com"
    assert fork_items[1].created_by is None


def test_fork_conversation_default_title(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """When no title is given, fork derives one from the source title."""
    agent_store.create(
        agent_id="909c5b9f4c8a48c5d3ea9f34e6a6cc47",
        name="fork-title",
        bundle_location="909c5b9f4c8a48c5d3ea9f34e6a6cc47/fakehash",
    )
    source = conversation_store.create_conversation(
        agent_id="909c5b9f4c8a48c5d3ea9f34e6a6cc47",
        title="Chat about Python",
    )
    fork = conversation_store.fork_conversation(source.id)

    assert fork.title == "Fork of Chat about Python"


def test_fork_conversation_empty_source(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Forking a conversation with no items produces an empty fork."""
    agent_store.create(
        agent_id="bd68e16fae506630f309e6e4a0674c0d",
        name="fork-empty",
        bundle_location="bd68e16fae506630f309e6e4a0674c0d/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="bd68e16fae506630f309e6e4a0674c0d")
    fork = conversation_store.fork_conversation(source.id)

    fork_items = conversation_store.list_items(fork.id)
    assert fork_items.data == [], "Fork of an empty conversation should have no items"
    assert fork.agent_id == "bd68e16fae506630f309e6e4a0674c0d"


def test_fork_conversation_nonexistent_raises(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Forking a non-existent conversation raises LookupError."""
    with pytest.raises(LookupError, match="conversation not found"):
        conversation_store.fork_conversation("1d0b12236c77f69f5073a53583de1a3f")


def test_fork_conversation_copies_labels(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Labels on the source conversation are copied to the fork."""
    agent_store.create(
        agent_id="f1afc45b190c3da9cec1acf12aa3600f",
        name="fork-labels",
        bundle_location="f1afc45b190c3da9cec1acf12aa3600f/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="f1afc45b190c3da9cec1acf12aa3600f")
    conversation_store.set_labels(source.id, {"sensitivity": "high", "dept": "eng"})

    fork = conversation_store.fork_conversation(source.id)
    # Both labels must be copied — a mismatch means the store's fork
    # skipped the label-copy step or only copied partial keys.
    assert fork.labels == {"sensitivity": "high", "dept": "eng"}, (
        "Fork should inherit all labels from the source conversation"
    )


def test_fork_conversation_drops_instance_scoped_labels(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """
    Instance-scoped labels are NOT copied to the fork.

    The native bridge-id labels and the context metrics belong to the
    source's running instance. Copying the bridge-id in particular
    pointed a forked claude-native session at the SOURCE's bridge — the
    launched terminal + web injection keyed off it and hit "session no
    longer active after /clear" because the bridge's active-session
    marker wasn't the clone. The fork must drop them (and re-bind its
    own runtime), while ordinary labels still copy.

    The DANGEROUS codex full-bypass directive is in the same set for a
    different reason: a fork is a new session + workspace, so re-arming
    ``--dangerously-bypass-approvals-and-sandbox`` there with no typed
    re-confirmation would violate the "impossible to enable accidentally"
    contract (#657). It must be dropped so the clone opts in afresh.
    """
    agent_store.create(
        agent_id="f88a23d7428c44557a974c2e07787713",
        name="fork-instance",
        bundle_location="f88a23d7428c44557a974c2e07787713/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="f88a23d7428c44557a974c2e07787713")
    conversation_store.set_labels(
        source.id,
        {
            "omnigent.claude_native.bridge_id": source.id,
            "omnigent.codex_native.bridge_id": source.id,
            "omnigent.last_context_tokens": "39903",
            "omnigent.last_context_window": "1000000",
            # The dangerous bypass opt-in must NOT ride into the fork.
            "omnigent.codex_native.bypass_sandbox": "1",
            # Creation origin belongs to the source, not the fork.
            "omnigent.created_by_session_id": "original-manager",
            # An ordinary, non-instance label that SHOULD carry over.
            "omnigent.wrapper": "claude-code-native-ui",
        },
    )

    fork = conversation_store.fork_conversation(source.id)

    # The clone keeps the harness identity (wrapper) but none of the
    # source's per-instance state. A bridge-id here would re-introduce
    # the cross-bridge bug; the metrics would show the source's stale
    # usage.
    assert fork.labels == {"omnigent.wrapper": "claude-code-native-ui"}, (
        f"Fork must drop instance-scoped labels, kept {fork.labels!r}"
    )
    assert fork.session_todos == []


def test_fork_extra_labels_rearm_bypass_over_the_always_drop(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """``extra_labels`` stamps AFTER the drop, so a deliberate opt-in wins.

    The source's own bypass label is always dropped (instance-scoped), so a
    bypass-armed source can't silently re-arm its clone. But when the fork
    dialog explicitly re-arms bypass, the route passes it via ``extra_labels``,
    which the store applies last — the fork ends up armed even though the
    source's identical label was dropped on the same fork.
    """
    agent_store.create(
        agent_id="c1a2b3c4d5e6f7081920314253647586",
        name="fork-bypass",
        bundle_location="c1a2b3c4d5e6f7081920314253647586/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="c1a2b3c4d5e6f7081920314253647586")
    conversation_store.set_labels(source.id, {"omnigent.codex_native.bypass_sandbox": "1"})

    # Same-agent fork WITHOUT the opt-in: the source's label is dropped.
    plain = conversation_store.fork_conversation(source.id)
    assert "omnigent.codex_native.bypass_sandbox" not in plain.labels

    # WITH the opt-in via extra_labels: armed on the fork despite the drop.
    armed = conversation_store.fork_conversation(
        source.id,
        extra_labels={"omnigent.codex_native.bypass_sandbox": "1"},
    )
    assert armed.labels.get("omnigent.codex_native.bypass_sandbox") == "1", (
        f"extra_labels must re-arm bypass over the always-drop, got {armed.labels!r}"
    )


def test_fork_conversation_stamps_source_external_session_id(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """
    The source's native session id is stamped on the fork as a one-shot
    resume directive, while the clone's own ``external_session_id`` stays
    NULL.

    A native harness launching the clone uses
    ``omnigent.fork.source_external_session_id`` to resume + branch the
    source's local transcript (Claude Code ``--fork-session``), so the
    clone opens with prior history. The clone is NOT that session, so its
    own ``external_session_id`` must remain unset until it captures its
    own on first launch. Sources without a native session get no label.
    """
    agent_store.create(
        agent_id="f27f858bf73f99ab4bdef6152e0f8729",
        name="fork-ext",
        bundle_location="f27f858bf73f99ab4bdef6152e0f8729/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="f27f858bf73f99ab4bdef6152e0f8729")
    conversation_store.set_external_session_id(source.id, "claude-uuid-abc")

    fork = conversation_store.fork_conversation(source.id)

    # Directive carries the SOURCE's claude uuid for the resume+fork launch.
    assert fork.labels.get("omnigent.fork.source_external_session_id") == "claude-uuid-abc", (
        f"Fork should carry the source's external session id, got {fork.labels!r}"
    )
    # The clone is a fresh session — it has no native session of its own
    # yet. Copying external_session_id would make two Omnigent sessions claim
    # the same Claude session.
    reloaded = conversation_store.get_conversation(fork.id)
    assert reloaded is not None
    assert reloaded.external_session_id is None, (
        "Fork must not inherit the source's external_session_id"
    )


def test_fork_conversation_no_external_session_id_no_directive(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A source with no native session id stamps no fork directive."""
    agent_store.create(
        agent_id="51b730ece6dd86c0b9d83180634d3eb9",
        name="fork-noext",
        bundle_location="51b730ece6dd86c0b9d83180634d3eb9/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="51b730ece6dd86c0b9d83180634d3eb9")

    fork = conversation_store.fork_conversation(source.id)

    assert "omnigent.fork.source_external_session_id" not in fork.labels, (
        f"No source native session → no resume directive, got {fork.labels!r}"
    )


def _append_three_responses(
    conversation_store: SqlAlchemyConversationStore,
    conversation_id: str,
) -> None:
    """
    Append three user/assistant turns under distinct response ids.

    Builds the fixture history for the fork-truncation tests: response
    ``resp_001`` ("Q1"/"A1"), ``resp_002`` ("Q2"/"A2"), and
    ``resp_003`` ("Q3"/"A3"), six items total in chronological order.

    :param conversation_store: Store to append into.
    :param conversation_id: Target conversation id, e.g.
        ``"d1f9214d74c38b9f9a9db17ed8352dc4"``.
    """
    for index in (1, 2, 3):
        conversation_store.append(
            conversation_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"resp_00{index}",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": f"Q{index}"}],
                    ),
                ),
                NewConversationItem(
                    type="message",
                    response_id=f"resp_00{index}",
                    data=MessageData(
                        role="assistant",
                        content=[{"type": "output_text", "text": f"A{index}"}],
                        agent="test-agent",
                    ),
                ),
            ],
        )


def test_fork_conversation_up_to_response_truncates_items(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """``up_to_response_id`` copies history through that response's last item.

    Forking at the middle response must copy every item up to and
    including the LAST item of that response (never ending mid-turn)
    and drop everything after it, while leaving the source untouched.
    """
    agent_store.create(
        agent_id="1e63c4993591d0eed8605bac4927a143",
        name="fork-trunc",
        bundle_location="1e63c4993591d0eed8605bac4927a143/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="1e63c4993591d0eed8605bac4927a143")
    _append_three_responses(conversation_store, source.id)

    fork = conversation_store.fork_conversation(source.id, up_to_response_id="resp_002")

    fork_texts = [
        part["text"]
        for item in conversation_store.list_items(fork.id).data
        for part in item.data.content  # type: ignore[union-attr]
    ]
    # Both items of resp_002 are included (the cutoff is the response's
    # LAST item) and resp_003 is dropped. A1-only would mean the cutoff
    # used the response's FIRST item; any Q3/A3 means no truncation.
    assert fork_texts == ["Q1", "A1", "Q2", "A2"], (
        f"Fork should contain history through resp_002 only, got {fork_texts}"
    )
    # The source keeps its full 6-item history — fork must never mutate it.
    assert len(conversation_store.list_items(source.id).data) == 6


def test_fork_conversation_truncated_drops_external_session_directive(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A truncated fork omits the native resume directive but keeps carry-history.

    If ``omnigent.fork.source_external_session_id`` were stamped, the
    runner would clone the source's FULL native transcript and resume
    it — resurrecting the truncated turns. The directive must be
    omitted so the runner's carry-history fork-rebuild path
    synthesizes the transcript from the truncated items instead.
    """
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    )

    agent_store.create(
        agent_id="ab940db594b0b58507f706fa30a355b9",
        name="fork-trunc-ext",
        bundle_location="ab940db594b0b58507f706fa30a355b9/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="ab940db594b0b58507f706fa30a355b9")
    conversation_store.set_external_session_id(source.id, "claude-uuid-trunc")
    _append_three_responses(conversation_store, source.id)

    fork = conversation_store.fork_conversation(
        source.id,
        carry_history_into_native=True,
        up_to_response_id="resp_001",
    )

    assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in fork.labels, (
        f"Truncated fork must not carry the full-transcript resume directive, got {fork.labels!r}"
    )
    # Carry-history still stamps: the runner needs it to rebuild the
    # native transcript from the truncated items rather than launch fresh.
    assert fork.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"


@pytest.mark.parametrize("cutoff", ["up_to_response_id", "before_item_id", "cross_family"])
def test_fork_of_a_fork_drops_inherited_native_directive(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
    cutoff: str,
) -> None:
    """A truncated or cross-family fork drops the native directive its source inherited.

    Fork A into B, then truncate B or fork it the way a cross-family fork
    does (``resume_source_native_session=False``): an inherited directive
    naming A's native session would make the runner clone A's full
    transcript, bringing back discarded turns or handing the target a
    transcript in the wrong format.
    """
    from omnigent.stores.conversation_store import FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY

    agent_store.create(
        agent_id="9d1f0e2c3b4a49588f7e6d5c4b3a2910",
        name="fork-of-fork-trunc",
        bundle_location="9d1f0e2c3b4a49588f7e6d5c4b3a2910/fakehash",
    )
    chat_a = conversation_store.create_conversation(agent_id="9d1f0e2c3b4a49588f7e6d5c4b3a2910")
    conversation_store.set_external_session_id(chat_a.id, "claude-uuid-a")
    _append_three_responses(conversation_store, chat_a.id)
    chat_b = conversation_store.fork_conversation(chat_a.id)
    assert chat_b.labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY) == "claude-uuid-a"
    conversation_store.set_external_session_id(chat_b.id, "claude-uuid-b")

    second_prompt_id = conversation_store.list_items(chat_b.id).data[2].id
    cutoff_kwargs: dict[str, Any] = {
        "up_to_response_id": {"up_to_response_id": "resp_001"},
        "before_item_id": {"before_item_id": second_prompt_id},
        "cross_family": {"resume_source_native_session": False},
    }[cutoff]
    fork = conversation_store.fork_conversation(chat_b.id, **cutoff_kwargs)

    assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in fork.labels, fork.labels
    if cutoff == "cross_family":
        assert len(conversation_store.list_items(fork.id).data) == 6


def test_fork_conversation_cross_family_drops_external_session_directive(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """``resume_source_native_session=False`` omits the native resume directive.

    A cross-family fork (e.g. codex-native source → claude-native target)
    must not stamp ``omnigent.fork.source_external_session_id``: the
    source's native transcript is the wrong format for the target harness,
    and the runner's clone path launches FRESH when its clone attempt
    fails — silently losing history. Omitting the directive routes the
    runner to the carry-history rebuild path (native transcript built from
    the copied Omnigent items) instead.
    """
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    )

    agent_store.create(
        agent_id="203798a08983a6a0d0290e53cf717e65",
        name="fork-xfam",
        bundle_location="203798a08983a6a0d0290e53cf717e65/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="203798a08983a6a0d0290e53cf717e65")
    # A codex thread id on the source: resumable only by a codex target.
    conversation_store.set_external_session_id(source.id, "codex-thread-xfam")
    _append_three_responses(conversation_store, source.id)

    fork = conversation_store.fork_conversation(
        source.id,
        carry_history_into_native=True,
        resume_source_native_session=False,
    )

    # Despite a FULL (untruncated) fork of a source with a native session,
    # the directive must be absent — present would mean the cross-family
    # gate regressed and the runner will attempt a doomed transcript clone.
    assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in fork.labels, (
        f"Cross-family fork must not stamp the source's native session id, got {fork.labels!r}"
    )
    # Carry-history still stamps so the runner rebuilds from the copied items.
    assert fork.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1", (
        f"cross-family fork must stamp carry-history for rebuild, got {fork.labels!r}"
    )


def test_fork_conversation_up_to_last_response_keeps_external_directive(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Truncating at the LAST response is treated as a full fork.

    The copy is equivalent to a full fork, so the resume directive is
    kept — the runner can still clone the source's native transcript
    verbatim (full fidelity) instead of rebuilding from items.
    """
    from omnigent.stores.conversation_store import FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY

    agent_store.create(
        agent_id="c774126dd8d6bf6ca0d1baba1893dec2",
        name="fork-trunc-last",
        bundle_location="c774126dd8d6bf6ca0d1baba1893dec2/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="c774126dd8d6bf6ca0d1baba1893dec2")
    conversation_store.set_external_session_id(source.id, "claude-uuid-last")
    _append_three_responses(conversation_store, source.id)

    fork = conversation_store.fork_conversation(source.id, up_to_response_id="resp_003")

    # All 6 items copied — the cutoff at the last response drops nothing.
    assert len(conversation_store.list_items(fork.id).data) == 6
    assert fork.labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY) == "claude-uuid-last", (
        f"Cutoff at the last response is a full fork and must keep the resume "
        f"directive, got {fork.labels!r}"
    )


def test_fork_conversation_up_to_unknown_response_raises(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """An ``up_to_response_id`` matching no item raises ValueError.

    Silently copying the full history would fork far more context than
    the user selected (stale client state); the store must fail loud
    and create nothing.
    """
    agent_store.create(
        agent_id="8114524af82a012591d6af5a76e7773c",
        name="fork-trunc-bad",
        bundle_location="8114524af82a012591d6af5a76e7773c/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="8114524af82a012591d6af5a76e7773c")
    _append_three_responses(conversation_store, source.id)

    with pytest.raises(ValueError, match="resp_nope"):
        conversation_store.fork_conversation(source.id, up_to_response_id="resp_nope")


def test_fork_conversation_before_item_drops_the_item_and_later_history(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
    db_uri: str,
) -> None:
    """``before_item_id`` copies only the items positioned before that item.

    The fork keeps everything before the item, drops the item and the turns
    after it, and never resumes the source's full native transcript. The
    first item leaves nothing to copy; unknown or combined cutoffs fail. A
    fork that copies no items behaves the same and accepts no cutoff.
    """
    from omnigent.stores.conversation_store import FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY

    agent_store.create(
        agent_id="5b0d3c5e1f7a4f6e9a2b8c4d1e3f5a7b",
        name="fork-before-item",
        bundle_location="5b0d3c5e1f7a4f6e9a2b8c4d1e3f5a7b/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="5b0d3c5e1f7a4f6e9a2b8c4d1e3f5a7b")
    conversation_store.set_external_session_id(source.id, "claude-uuid-before")
    _append_three_responses(conversation_store, source.id)
    source_items = conversation_store.list_items(source.id).data
    second_prompt, first_prompt = source_items[2], source_items[0]

    def fork_texts(fork_id: str) -> list[str]:
        return [
            part["text"]
            for item in conversation_store.list_items(fork_id).data
            for part in item.data.content  # type: ignore[union-attr]
        ]

    fork = conversation_store.fork_conversation(source.id, before_item_id=second_prompt.id)
    assert fork_texts(fork.id) == ["Q1", "A1"]
    assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in fork.labels

    # A rewind continues the source in place: the cutoff holds, and the fork
    # is born on the source's host.
    HostStore(db_uri).upsert_on_connect("f" * 32, "laptop", RESERVED_USER_LOCAL)
    conversation_store.set_host_id(source.id, "f" * 32, "/work/repo", "main")
    rewound = conversation_store.fork_conversation(
        source.id, before_item_id=second_prompt.id, continue_source=True
    )
    assert fork_texts(rewound.id) == ["Q1", "A1"]
    assert (rewound.host_id, rewound.workspace, rewound.git_branch) == (
        "f" * 32,
        "/work/repo",
        "main",
    )

    first = conversation_store.fork_conversation(source.id, before_item_id=first_prompt.id)
    assert fork_texts(first.id) == []
    assert len(conversation_store.list_items(source.id).data) == 6

    missing_item_id = "f" * 32
    with pytest.raises(ValueError, match=missing_item_id):
        conversation_store.fork_conversation(source.id, before_item_id=missing_item_id)
    with pytest.raises(ValueError, match="mutually exclusive"):
        conversation_store.fork_conversation(
            source.id, up_to_response_id="resp_001", before_item_id=second_prompt.id
        )

    # ``copy_items=False`` copies nothing and, as a truncation, never resumes
    # the source's native transcript; it takes no cutoff.
    empty = conversation_store.fork_conversation(source.id, copy_items=False)
    assert fork_texts(empty.id) == []
    assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in empty.labels
    for cutoff in ({"before_item_id": second_prompt.id}, {"up_to_response_id": "resp_001"}):
        with pytest.raises(ValueError, match="copy_items=False"):
            conversation_store.fork_conversation(source.id, copy_items=False, **cutoff)


def test_continuation_fork_and_host_teardown_serialize_on_the_host_row(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """A teardown racing a continuation's fork waits for it, then keeps the host.

    The continuation copies its source's host while holding the host row lock
    that host deletion takes. Deleting the source and its host while the
    continuation's metadata is mid-insert must block on that lock and then see
    the continuation, rather than tear the host down under it. (SQLite already
    serializes the two writes; the row lock matters on Postgres and MySQL.)
    """
    from omnigent.db.utils import now_epoch

    hosts = HostStore(db_uri)
    host_id = uuid.uuid4().hex
    hosts.register_managed_host(
        host_id=host_id,
        name="continued-sandbox",
        user_id=RESERVED_USER_LOCAL,
        token="launch-token",
        provider="modal",
        sandbox_id="sb-continued",
        token_expires_at=now_epoch() + 3600,
    )
    source = conversation_store.create_conversation(host_id=host_id, workspace="/work")
    torn_down: list[object] = []

    def delete_source_and_host() -> None:
        asyncio.run(conversation_store.delete_conversation(source.id))
        torn_down.append(hosts.delete_host(host_id, keep_if_bound=True))

    deleter = threading.Thread(target=delete_source_and_host)

    def race_the_insert(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if (
            deleter.is_alive()
            or torn_down
            or not statement.lstrip()
            .upper()
            .startswith("INSERT INTO OMNIGENT_CONVERSATION_METADATA")
        ):
            return
        deleter.start()
        # A teardown that skipped the host lock would finish in this window.
        deleter.join(timeout=1.0)

    event.listen(conversation_store._engine, "before_cursor_execute", race_the_insert)
    try:
        fork = conversation_store.fork_conversation(
            source.id, copy_items=False, continue_source=True
        )
    finally:
        event.remove(conversation_store._engine, "before_cursor_execute", race_the_insert)
    deleter.join(timeout=30)

    assert not deleter.is_alive()
    assert torn_down == [None]
    assert hosts.get_host(host_id) is not None
    continuation = conversation_store.get_conversation(fork.id)
    assert continuation is not None
    assert (continuation.host_id, continuation.workspace) == (host_id, "/work")


def test_fork_clone_agent_is_session_scoped(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A fork that clones an agent creates a session-scoped row, not a built-in.

    The clone must be born with ``kind='session'`` so it never appears in
    the built-in agent list (``kind='template'``) that backs the fork
    picker — the regression that surfaced as duplicate "Claude Code" /
    "Codex" entries in the fork dialog.
    """
    agent_store.create(
        agent_id="2f9e296b0ecfc976c94f8630a80881f8",
        name="claude-native-ui",
        bundle_location="2f9e296b0ecfc976c94f8630a80881f8/hash",
    )
    source = conversation_store.create_conversation(agent_id="2f9e296b0ecfc976c94f8630a80881f8")

    fork = conversation_store.fork_conversation(
        source.id,
        agent_id="42176d50dd2adf7a0ad796da46b94968",
        cloned_agent_name="claude-native-ui (fork 267eeb019e971bf79ab32a875543d2ed)",
        cloned_agent_bundle_location="2f9e296b0ecfc976c94f8630a80881f8/hash",
        cloned_agent_description=None,
    )

    assert fork.agent_id == "42176d50dd2adf7a0ad796da46b94968"
    cloned = agent_store.get("42176d50dd2adf7a0ad796da46b94968")
    assert cloned is not None
    assert cloned.session_id == fork.id, "clone must be bound to the fork session"
    # The clone is session-scoped, so it must NOT leak into the built-in
    # list (the source built-in is the only template-name row).
    builtin_ids = {a.id for a in agent_store.list(limit=100).data}
    assert "42176d50dd2adf7a0ad796da46b94968" not in builtin_ids
    assert "2f9e296b0ecfc976c94f8630a80881f8" in builtin_ids


def test_cross_user_fork_copy_persists_as_the_forkers_agent(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A cross-user fork's copy row keeps the source's name and description, points
    at its own bundle, and is owned by the forker (not the source's owner)."""
    source = conversation_store.create_session_with_agent(
        agent_id="5c3f6b0e2a7d4e11b9a0c8d7e6f5a4b3",
        agent_name="orion",
        agent_bundle_location="5c3f6b0e2a7d4e11b9a0c8d7e6f5a4b3/hash",
        agent_description="coordinator",
        title="alice's session",
        created_by="alice@example.com",
    )

    fork = conversation_store.fork_conversation(
        source.conversation.id,
        agent_id="9d8c7b6a5f4e43d2a1b0c9d8e7f6a5b4",
        cloned_agent_name="orion",
        cloned_agent_bundle_location="9d8c7b6a5f4e43d2a1b0c9d8e7f6a5b4/hash",
        cloned_agent_description="coordinator",
        created_by="bob@example.com",
    )

    copy = agent_store.get(fork.agent_id or "")
    assert copy is not None
    assert (copy.name, copy.description, copy.bundle_location, copy.created_by) == (
        "orion",
        "coordinator",
        "9d8c7b6a5f4e43d2a1b0c9d8e7f6a5b4/hash",
        "bob@example.com",
    )
    assert copy.session_id == fork.id
    original = agent_store.get("5c3f6b0e2a7d4e11b9a0c8d7e6f5a4b3")
    assert original is not None and original.created_by == "alice@example.com"


def test_fork_clone_agent_failure_leaves_no_orphan(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A failed clone-fork rolls the agent row back — no orphaned built-in.

    Pre-fix the route pre-created the clone in its own committed
    transaction, so a fork failure (here a stale ``up_to_response_id``)
    orphaned a ``session_id IS NULL`` row that polluted the built-in agent
    catalog. Creating the clone inside the fork transaction means the
    failure rolls it back too.
    """
    agent_store.create(
        agent_id="778757750ea50dc358d584451281795d",
        name="codex-native-ui",
        bundle_location="778757750ea50dc358d584451281795d/hash",
    )
    source = conversation_store.create_conversation(agent_id="778757750ea50dc358d584451281795d")
    _append_three_responses(conversation_store, source.id)

    before = {a.id for a in agent_store.list(limit=100).data}
    with pytest.raises(ValueError, match="resp_nope"):
        conversation_store.fork_conversation(
            source.id,
            agent_id="77511ca47f5b6c6085061ccf10622eb5",
            cloned_agent_name="codex-native-ui (fork 267eeb019e971bf79ab32a875543d2ed)",
            cloned_agent_bundle_location="778757750ea50dc358d584451281795d/hash",
            up_to_response_id="resp_nope",
        )

    # The clone must not exist at all, and the built-in list is unchanged.
    assert agent_store.get("77511ca47f5b6c6085061ccf10622eb5") is None
    after = {a.id for a in agent_store.list(limit=100).data}
    assert after == before


def test_instance_scoped_label_keys_match_harness_constants() -> None:
    """
    The store's instance-scoped denylist matches the harness label keys.

    The store hard-codes the bridge-id literals (to avoid importing
    harness modules into the persistence layer). This guards against
    drift: if a harness renames its bridge-id label key, the literal in
    :data:`_INSTANCE_SCOPED_LABEL_KEYS` would silently stop matching and
    forks would re-inherit the source's bridge. Importing the real
    constants here makes that rename fail loudly at test time.
    """
    from omnigent.harnesses.claude_native.bridge import BRIDGE_ID_LABEL_KEY
    from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY
    from omnigent.stores.conversation_store import _INSTANCE_SCOPED_LABEL_KEYS

    # Each harness's canonical bridge-id key must be in the denylist; a
    # miss means a rename slipped past the store's hard-coded literal.
    assert BRIDGE_ID_LABEL_KEY in _INSTANCE_SCOPED_LABEL_KEYS
    assert CODEX_NATIVE_BRIDGE_ID_LABEL_KEY in _INSTANCE_SCOPED_LABEL_KEYS


def test_fork_only_dropped_label_keys_match_sandbox_repo_constant() -> None:
    """
    The store's fork-only denylist matches the server's sandbox-repo key.

    The store hard-codes the repository literal (to avoid importing the
    server into the persistence layer). If the server renames
    ``MANAGED_REPO_LABEL_KEY``, the literal in
    :data:`_FORK_ONLY_DROPPED_LABEL_KEYS` would silently stop matching and
    a fork would re-inherit the source's repository — a clone that asked
    for an empty sandbox would get the source's repo re-cloned into it on
    the first relaunch. Importing the real constant here makes that rename
    fail loudly at test time.
    """
    from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY, REQUESTED_HOST_ID_LABEL_KEY
    from omnigent.stores.conversation_store import _FORK_ONLY_DROPPED_LABEL_KEYS

    assert MANAGED_REPO_LABEL_KEY in _FORK_ONLY_DROPPED_LABEL_KEYS
    assert REQUESTED_HOST_ID_LABEL_KEY in _FORK_ONLY_DROPPED_LABEL_KEYS


def test_fork_conversation_copies_reasoning_effort(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Fork inherits the source's reasoning_effort setting."""
    agent_store.create(
        agent_id="1452a86e49ece29f759b09f04d96c57b",
        name="fork-reasoning",
        bundle_location="1452a86e49ece29f759b09f04d96c57b/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="1452a86e49ece29f759b09f04d96c57b")
    conversation_store.update_conversation(source.id, reasoning_effort="high")

    fork = conversation_store.fork_conversation(source.id)

    # A wrong value means fork_conversation didn't copy the
    # reasoning_effort column — the fork would silently use the
    # default effort level instead of the source's setting.
    assert fork.reasoning_effort == "high", "Fork should inherit reasoning_effort from the source"


def test_fork_conversation_copies_terminal_launch_args(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """Fork inherits the source's terminal_launch_args setting."""
    agent_store.create(
        agent_id="864e495d9e1b288de879148957c0ae9a",
        name="fork-tla",
        bundle_location="864e495d9e1b288de879148957c0ae9a/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="864e495d9e1b288de879148957c0ae9a")
    conversation_store.update_conversation(
        source.id,
        terminal_launch_args=["--dangerously-skip-permissions"],
    )

    fork = conversation_store.fork_conversation(source.id)

    # A wrong value means fork_conversation didn't copy the
    # terminal_launch_args column — a forked native session would
    # silently lose its launch flags (consistent with how the fork
    # copies reasoning_effort / model_override).
    assert fork.terminal_launch_args == ["--dangerously-skip-permissions"], (
        "Fork should inherit terminal_launch_args from the source"
    )


def test_fork_conversation_copy_model_settings_false_resets(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """``copy_model_settings=False`` drops the source's model settings.

    A model id is provider-bound, so a fork that switches to a different
    provider family must NOT inherit the source's ``model_override`` /
    ``reasoning_effort`` — they'd name a model the new provider can't
    serve. Both must reset to ``None`` (the bound agent's defaults), while
    the default (``True``) still copies them.
    """
    agent_store.create(
        agent_id="6bfca10f1de66d54bdff530d697d1b68",
        name="fork-cms",
        bundle_location="6bfca10f1de66d54bdff530d697d1b68/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="6bfca10f1de66d54bdff530d697d1b68")
    conversation_store.update_conversation(
        source.id, reasoning_effort="high", model_override="claude-opus-4"
    )

    fork = conversation_store.fork_conversation(source.id, copy_model_settings=False)

    reloaded = conversation_store.get_conversation(fork.id)
    assert reloaded is not None
    # Both reset — a non-None value means the cross-family reset didn't
    # apply and the fork would launch pointing at an incompatible model.
    assert reloaded.model_override is None, (
        "copy_model_settings=False must drop the source's model_override"
    )
    assert reloaded.reasoning_effort is None, (
        "copy_model_settings=False must drop the source's reasoning_effort"
    )

    # Control: the default still copies, proving the reset is gated on the
    # flag and not a blanket drop.
    fork_default = conversation_store.fork_conversation(source.id)
    reloaded_default = conversation_store.get_conversation(fork_default.id)
    assert reloaded_default is not None
    assert reloaded_default.model_override == "claude-opus-4"
    assert reloaded_default.reasoning_effort == "high"


def test_fork_conversation_carry_history_into_native_stamps_label(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """``carry_history_into_native=True`` stamps the carry-history directive.

    The runner reads ``omnigent.fork.carry_history`` to decide whether a
    native target rebuilds its transcript (vs launching fresh). The label
    must be set only when the flag is passed; the default leaves it off so
    a normal fork into a native target doesn't trigger a rebuild from the
    wrong items.
    """
    from omnigent.stores.conversation_store import FORK_CARRY_HISTORY_LABEL_KEY

    agent_store.create(
        agent_id="69ca49f61d21b0fe5219340e39afecf4",
        name="fork-carry",
        bundle_location="69ca49f61d21b0fe5219340e39afecf4/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="69ca49f61d21b0fe5219340e39afecf4")

    carried = conversation_store.fork_conversation(source.id, carry_history_into_native=True)
    assert carried.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1", (
        f"carry_history_into_native=True must stamp the directive, got {carried.labels!r}"
    )

    # Default (False): no directive, so a native target launches fresh.
    plain = conversation_store.fork_conversation(source.id)
    assert FORK_CARRY_HISTORY_LABEL_KEY not in plain.labels, (
        f"Default fork must not stamp the carry-history directive, got {plain.labels!r}"
    )


def test_fork_conversation_agent_id_override(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """When agent_id is passed, the fork binds to the override
    instead of the source's agent.
    """
    agent_store.create(
        agent_id="6239422fb5e1335506bb6dedf0f5e8cb",
        name="original-agent",
        bundle_location="6239422fb5e1335506bb6dedf0f5e8cb/fakehash",
    )
    agent_store.create(
        agent_id="ef45a1fbab40c51165f0fe615492ef91",
        name="cloned-agent",
        bundle_location="6239422fb5e1335506bb6dedf0f5e8cb/fakehash",
    )
    source = conversation_store.create_conversation(agent_id="6239422fb5e1335506bb6dedf0f5e8cb")

    fork = conversation_store.fork_conversation(
        source.id,
        agent_id="ef45a1fbab40c51165f0fe615492ef91",
    )

    assert fork.agent_id == "ef45a1fbab40c51165f0fe615492ef91", (
        "Fork should use the overridden agent_id, not the source's"
    )


def test_get_session_connectivity_batches_runner_and_host(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """
    ``get_session_connectivity`` returns runner/host per id.

    This is the bulk read powering the ``/health`` online-dot path: it
    replaced an N+1 fan-out of ``get_conversation`` (plus a labels query
    each). Liveness is now purely "is the tunnel up / is the host
    fresh" — the retired ``omnigent.stopped`` marker is no longer a
    field on the result. The test pins both binding fields the dot
    decision needs, across a mix of bindings in one call:

    - a runner-bound session reports its ``runner_id`` and no host;
    - a host-bound session reports its ``host_id`` and no runner;
    - an unknown id is absent from the result (callers treat that as
      reachable, matching the legacy single-row path).
    """
    _register_host(db_uri, "a6bfc420101272fcd5906a9eff904dfd")
    runner_bound = conversation_store.create_conversation(runner_id="runner_xyz")
    host_bound = conversation_store.create_conversation(
        host_id="a6bfc420101272fcd5906a9eff904dfd", workspace="/tmp/ws"
    )

    result = conversation_store.get_session_connectivity(
        [runner_bound.id, host_bound.id, "fee171f70cf25c4cff8203046e727fd4"]
    )

    assert set(result) == {runner_bound.id, host_bound.id}
    assert result[runner_bound.id].runner_id == "runner_xyz"
    assert result[runner_bound.id].host_id is None
    assert result[host_bound.id].host_id == "a6bfc420101272fcd5906a9eff904dfd"
    assert result[host_bound.id].runner_id is None
    # None of these are forks of a coding session, so needs_workspace is
    # off across the board — a True here would wrongly force the online
    # dot off for a normally-bound session.
    assert result[runner_bound.id].needs_workspace is False
    assert result[host_bound.id].needs_workspace is False


def test_get_session_connectivity_reports_needs_workspace_for_fork(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The fork-source label surfaces as ``needs_workspace=True``.

    A fork of a session that had a working directory carries the
    ``omnigent.fork.source_id`` label (set by ``fork_conversation``).
    ``get_session_connectivity`` must report ``needs_workspace=True`` for
    it — that flag is what makes ``_bulk_session_liveness`` mark the
    unbound clone offline so the UI prompts for a directory instead of
    dropping the first message.
    """
    fork = conversation_store.create_conversation()
    conversation_store.set_labels(
        fork.id, {"omnigent.fork.source_id": "e9f8f58523cec9a57d3bdf93be543e8c"}
    )
    plain = conversation_store.create_conversation()

    result = conversation_store.get_session_connectivity([fork.id, plain.id])

    # Fork-source label present → needs_workspace on. A False here means
    # the label SELECT or the flag computation dropped the fork key.
    assert result[fork.id].needs_workspace is True
    # No label → in-process resumable, needs_workspace off. This is the
    # CUJ-2 chat-only fork path that must stay reachable.
    assert result[plain.id].needs_workspace is False


def test_get_session_connectivity_reports_imported(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    The import-source label surfaces as ``imported=True``.

    An imported transcript carries the ``omnigent.import.source`` label and
    has no live executor, so ``get_session_connectivity`` must report
    ``imported=True`` — the flag that makes ``_bulk_session_liveness`` mark
    the unbound import offline so the open view offers the resume picker
    instead of treating it as a reachable in-process session.
    """
    imported = conversation_store.create_conversation()
    conversation_store.set_labels(imported.id, {"omnigent.import.source": "claude"})
    plain = conversation_store.create_conversation()

    result = conversation_store.get_session_connectivity([imported.id, plain.id])

    assert result[imported.id].imported is True
    assert result[plain.id].imported is False


def test_get_session_connectivity_empty_input_skips_query(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    ``get_session_connectivity([])`` returns ``{}`` without a query.

    The single-session ``/health`` variant and an empty sidebar both
    hit this; it must short-circuit rather than issue an ``IN ()``.
    """
    assert conversation_store.get_session_connectivity([]) == {}


# ── Per-user daily cost rollup ────────────────────────


def test_get_daily_cost_missing_returns_zero(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A (user, day) with no recorded spend reads as ``0.0``."""
    assert conversation_store.get_daily_cost("alice@example.com", "2026-06-05") == 0.0


def test_add_daily_cost_accumulates(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Repeated adds for the same (user, day) sum into one total."""
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", 1.25)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", 0.75)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", 2.00)

    # 1.25 + 0.75 + 2.00 = 4.00 proves each delta was added, not overwritten.
    assert conversation_store.get_daily_cost("alice@example.com", "2026-06-05") == pytest.approx(
        4.00
    )


def test_add_daily_cost_isolated_by_user_and_day(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Spend is partitioned by both user and UTC day; no cross-bleed."""
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", 5.0)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-06", 3.0)
    conversation_store.add_daily_cost("bob@example.com", "2026-06-05", 9.0)

    # Same user, different day: only that day's delta.
    assert conversation_store.get_daily_cost("alice@example.com", "2026-06-05") == pytest.approx(
        5.0
    )
    assert conversation_store.get_daily_cost("alice@example.com", "2026-06-06") == pytest.approx(
        3.0
    )
    # Different user, same day: isolated from alice.
    assert conversation_store.get_daily_cost("bob@example.com", "2026-06-05") == pytest.approx(9.0)


def test_add_daily_cost_nonpositive_is_noop(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``delta <= 0`` never creates or mutates a row."""
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", 0.0)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", -1.0)
    assert conversation_store.get_daily_cost("alice@example.com", "2026-06-05") == 0.0

    # A subsequent positive add still works and isn't polluted by the no-ops.
    conversation_store.add_daily_cost("alice@example.com", "2026-06-05", 2.5)
    assert conversation_store.get_daily_cost("alice@example.com", "2026-06-05") == pytest.approx(
        2.5
    )


def test_get_session_owner_returns_highest_level_grantee(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """The owner is the max-``level`` grantee, regardless of grant order."""
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    conv = conversation_store.create_conversation()
    perms = SqlAlchemyPermissionStore(db_uri)
    for user in ("reader@example.com", "alice@example.com", "editor@example.com"):
        # session_permissions.user_id is an FK to users.id.
        perms.ensure_user(user)
    perms.grant("reader@example.com", conv.id, 1)  # read
    perms.grant("alice@example.com", conv.id, 4)  # owner (LEVEL_OWNER)
    perms.grant("editor@example.com", conv.id, 2)  # edit

    # Owner (level 4) outranks the read/edit grants; if this returned a
    # lower-level grantee the ORDER BY level DESC ranking would be wrong.
    assert conversation_store.get_session_owner(conv.id) == "alice@example.com"


def test_get_session_owner_none_when_no_grants(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A session with no permission grants (single-user mode) has no owner."""
    conv = conversation_store.create_conversation()
    assert conversation_store.get_session_owner(conv.id) is None


def test_get_session_owner_excludes_public_sentinel(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A session with only a public grant (no real owner) returns None."""
    from omnigent.server.auth import RESERVED_USER_PUBLIC
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    conv = conversation_store.create_conversation()
    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(RESERVED_USER_PUBLIC)
    perms.grant(RESERVED_USER_PUBLIC, conv.id, 1)  # public read, no owner grant

    # Without the public-sentinel filter this would return "__public__"
    # (the only — hence highest-level — grant); the filter makes a
    # session with no real owner read as None instead.
    assert conversation_store.get_session_owner(conv.id) is None


# ── Per-user daily cost: ask-approved state ───────────


def test_get_daily_cost_state_missing_returns_zeros(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A (user, day) with no row reads as zeros for both fields."""
    state = conversation_store.get_daily_cost_state("alice@example.com", "2026-06-06")
    assert state == {"cost_usd": 0.0, "ask_approved_usd": 0.0}


def test_set_daily_ask_approved_does_not_clobber_cost(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Recording an approved checkpoint leaves accumulated cost intact."""
    conversation_store.add_daily_cost("alice@example.com", "2026-06-06", 3.0)
    conversation_store.set_daily_ask_approved("alice@example.com", "2026-06-06", 2.0)

    state = conversation_store.get_daily_cost_state("alice@example.com", "2026-06-06")
    # cost must survive the approval write (set touches only ask_approved_usd);
    # if it dropped to 0 the UPSERT wrongly overwrote cost_usd.
    assert state["cost_usd"] == pytest.approx(3.0)
    assert state["ask_approved_usd"] == pytest.approx(2.0)


def test_add_daily_cost_does_not_clobber_ask_approved(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Accumulating cost after an approval leaves the approval intact."""
    conversation_store.set_daily_ask_approved("alice@example.com", "2026-06-06", 2.0)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-06", 1.5)

    state = conversation_store.get_daily_cost_state("alice@example.com", "2026-06-06")
    # The increment UPSERT must only touch cost_usd; ask_approved survives.
    assert state["cost_usd"] == pytest.approx(1.5)
    assert state["ask_approved_usd"] == pytest.approx(2.0)


def test_set_daily_ask_approved_creates_row_when_absent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Approving with no prior row inserts a cost=0 row carrying the approval."""
    conversation_store.set_daily_ask_approved("alice@example.com", "2026-06-06", 0.05)
    state = conversation_store.get_daily_cost_state("alice@example.com", "2026-06-06")
    assert state["cost_usd"] == 0.0
    assert state["ask_approved_usd"] == pytest.approx(0.05)


def test_add_daily_cost_stacks_after_ask_approved(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Cost increments stack (not overwrite) even after an approval is set."""
    conversation_store.set_daily_ask_approved("alice@example.com", "2026-06-06", 2.0)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-06", 1.5)
    conversation_store.add_daily_cost("alice@example.com", "2026-06-06", 1.0)

    state = conversation_store.get_daily_cost_state("alice@example.com", "2026-06-06")
    # 1.5 + 1.0 proves the second add incremented rather than overwrote;
    # ask_approved untouched throughout.
    assert state["cost_usd"] == pytest.approx(2.5)
    assert state["ask_approved_usd"] == pytest.approx(2.0)


# ── set_session_state ─────────────────────────────────────────────────────


def test_set_session_state_persists(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """set_session_state writes a JSON-serializable dict to the conversation."""
    conv = conversation_store.create_conversation()
    state = {"cursor": 42, "flags": ["a", "b"]}
    conversation_store.set_session_state(conv.id, state)

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.session_state == state


def test_set_session_state_overwrites(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """set_session_state replaces the entire state dict."""
    conv = conversation_store.create_conversation()
    todos = [{"content": "keep", "status": "pending", "activeForm": "keeping"}]
    conversation_store.set_session_todos(conv.id, todos)
    conversation_store.set_session_state(conv.id, {"v": 1})
    conversation_store.set_session_state(
        conv.id,
        {"v": 2, "new_key": True, "_omnigent_native_plan_snapshot_v1": [{"forged": 1}]},
    )

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.session_state == {"v": 2, "new_key": True}
    assert fetched.session_todos == todos


def test_set_session_state_empty_dict(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """set_session_state with empty dict clears state."""
    conv = conversation_store.create_conversation()
    conversation_store.set_session_state(conv.id, {"old": True})
    conversation_store.set_session_state(conv.id, {})

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.session_state == {}


# ── set_session_usage ─────────────────────────────────────────────────────


def test_set_session_usage_persists(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """set_session_usage writes token usage to the conversation."""
    conv = conversation_store.create_conversation()
    usage = {"input_tokens": 1500, "output_tokens": 350, "total_tokens": 1850}
    conversation_store.set_session_usage(conv.id, usage)

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.session_usage == usage


def test_set_session_usage_overwrites(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """set_session_usage replaces the entire usage dict."""
    conv = conversation_store.create_conversation()
    conversation_store.set_session_usage(conv.id, {"input_tokens": 100})
    conversation_store.set_session_usage(conv.id, {"input_tokens": 200, "output_tokens": 50})

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.session_usage == {"input_tokens": 200, "output_tokens": 50}


# ── next_position counter (write-path MAX(position) scan removal) ──────


def _user_message(text: str, response_id: str = "resp_pos") -> NewConversationItem:
    """A minimal user message item for position-counter tests."""
    return NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


def _stored_next_position(
    conversation_store: SqlAlchemyConversationStore, conversation_id: str
) -> int | None:
    """Read the raw ``conversations.next_position`` counter for assertions."""
    from omnigent.db.db_models import SqlConversation

    with conversation_store._session("test_setup") as session:
        row = session.get(SqlConversation, (0, conversation_id))
        assert row is not None
        return row.next_position


def _stored_positions(
    conversation_store: SqlAlchemyConversationStore, conversation_id: str
) -> list[int]:
    """Raw item positions for a conversation, ascending — the source of
    truth ``list_items`` (which hides ``position``) cannot assert on."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationItem

    with conversation_store._session("test_setup") as session:
        return sorted(
            session.execute(
                select(SqlConversationItem.position).where(
                    SqlConversationItem.conversation_id == conversation_id
                )
            )
            .scalars()
            .all()
        )


def test_new_conversation_seeds_next_position_zero(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A freshly created conversation starts its position allocator at 0, so
    the first append reads the counter rather than scanning MAX(position)."""
    conv = conversation_store.create_conversation()
    assert _stored_next_position(conversation_store, conv.id) == 0


@pytest.mark.parametrize("batch_sizes", [[1], [1, 1, 1], [3], [2, 1, 4]])
def test_append_allocates_dense_positions_and_advances_counter(
    conversation_store: SqlAlchemyConversationStore,
    batch_sizes: list[int],
) -> None:
    """append() assigns contiguous positions from next_position and advances
    the counter by the batch size, so the stored counter always equals the
    total items appended — across single- and multi-item batches.

    Real store, real SQLite; asserts on the raw position column and counter,
    no mocks.
    """
    conv = conversation_store.create_conversation()
    total = 0
    for batch in batch_sizes:
        conversation_store.append(conv.id, [_user_message(f"m{total + i}") for i in range(batch)])
        total += batch
        assert _stored_positions(conversation_store, conv.id) == list(range(total))
        # The counter points one past the last item — the next position to hand out.
        assert _stored_next_position(conversation_store, conv.id) == total


def test_append_reads_counter_not_max_scan(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """append() allocates from the maintained counter, not a MAX(position)
    scan: advancing the counter past the real max makes the next item land at
    the counter value, which a scan-based implementation could never produce.
    """
    from omnigent.db.db_models import SqlConversation

    conv = conversation_store.create_conversation()
    conversation_store.append(conv.id, [_user_message("a"), _user_message("b")])
    # Real max position is 1; jump the counter ahead to 100.
    with conversation_store._session("test_setup") as session:
        session.get(SqlConversation, (0, conv.id)).next_position = 100

    conversation_store.append(conv.id, [_user_message("c")])

    # Position 100 (counter), not 2 (max + 1) — proves the scan path is unused.
    assert _stored_positions(conversation_store, conv.id) == [0, 1, 100]
    assert _stored_next_position(conversation_store, conv.id) == 101


@pytest.mark.parametrize("mixed_authors", [False, True])
def test_append_persists_batch_in_single_insert(
    conversation_store: SqlAlchemyConversationStore, mixed_authors: bool
) -> None:
    """A multi-item append writes every item in one bulk INSERT, not one
    statement per row — a per-row round-trip dominates import latency against a
    remote managed Postgres, so guard against a regression to it."""
    conv = conversation_store.create_conversation()
    items = [_user_message(f"m{i}") for i in range(10)]
    if mixed_authors:
        for i in range(0, len(items), 2):
            items[i] = items[i].model_copy(update={"created_by": "owner@example.test"})
    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        persisted = conversation_store.append(conv.id, items)

    # The FTS mirror is a separate table (conversation_items_fts); the regex
    # keeps it out by requiring the base table name to be followed by "(".
    item_inserts = [
        s for s in statements if re.search(r"insert into conversation_items\s*\(", s, re.I)
    ]
    assert len(item_inserts) == 1, item_inserts
    assert _stored_positions(conversation_store, conv.id) == list(range(10))
    assert conversation_store.list_items(conv.id).data == persisted
    assert [row.created_by for row in persisted] == [item.created_by for item in items]


@pytest.mark.parametrize(
    ("preexisting", "bounded"),
    [(0, False), (1, False), (3, False), (0, True), (3, True)],
)
def test_append_falls_back_to_scan_when_counter_null(
    conversation_store: SqlAlchemyConversationStore,
    preexisting: int,
    bounded: bool,
) -> None:
    """A conversation written before the counter existed has
    next_position = NULL. The next append falls back to a one-time
    position read (MAX(position) when bounded_store_reads is off, or
    ORDER BY position DESC LIMIT 1 when on) to place items correctly,
    then persists the advanced counter so subsequent appends are scan-free.
    """
    from sqlalchemy import update as sa_update

    from omnigent.db.db_models import SqlConversation, SqlConversationItem
    from omnigent.server.feature_flags import Feature

    conv = conversation_store.create_conversation()
    expected_existing: list[int] = []
    if preexisting:
        persisted = conversation_store.append(
            conv.id, [_user_message(f"pre{i}") for i in range(preexisting)]
        )
        # Introduce a position gap on multi-row cases so tests distinguish max(position)
        # from row count.
        if preexisting == 3:
            gapped = [0, 5, 10]
            with conversation_store._conv_session("test_setup") as session:
                for item, new_pos in zip(persisted, gapped, strict=True):
                    session.execute(
                        sa_update(SqlConversationItem)
                        .where(
                            SqlConversationItem.workspace_id == 0,
                            SqlConversationItem.conversation_id == conv.id,
                            SqlConversationItem.id == item.id,
                        )
                        .values(position=new_pos)
                    )
            expected_existing = gapped
        else:
            expected_existing = list(range(preexisting))
    # Simulate a pre-counter row: clear the maintained counter.
    with conversation_store._conv_session("test_setup") as session:
        session.get(SqlConversation, (0, conv.id)).next_position = None
    assert _stored_next_position(conversation_store, conv.id) is None

    features = {Feature.BOUNDED_STORE_READS} if bounded else set()
    with (
        serving_features(features),
        _capture_sql_with_params(conversation_store._conv_engine) as stmts,
    ):
        conversation_store.append(conv.id, [_user_message("new")])

    next_expected = (expected_existing[-1] + 1) if expected_existing else 0
    # The fallback read placed the new item right after the existing max...
    assert _stored_positions(conversation_store, conv.id) == [*expected_existing, next_expected]
    # ...and the counter is now backfilled, so the next append won't scan.
    assert _stored_next_position(conversation_store, conv.id) == next_expected + 1

    pos_sql = [(s, p) for s, p in stmts if "FROM conversation_items" in s]
    assert len(pos_sql) == 1
    if bounded:
        assert "ORDER BY conversation_items.position DESC" in pos_sql[0][0]
        assert _extract_sql_limits(*pos_sql[0]) == [1]
        assert "max(" not in pos_sql[0][0].lower()
        if conversation_store._conv_engine.dialect.name == "mysql":
            assert "FORCE INDEX (ix_conversation_items_conversation_id_position)" in pos_sql[0][0]
    else:
        assert "max(" in pos_sql[0][0].lower()
        assert "FORCE INDEX" not in pos_sql[0][0]


def test_fork_seeds_next_position_from_copied_items(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A full fork seeds the clone's allocator from the number of copied items,
    so the clone's first append is scan-free and collision-free."""
    agent_store.create(
        agent_id="ff3484a650590e134422ae11acaae3ac",
        name="fork-pos",
        bundle_location="ff3484a650590e134422ae11acaae3ac/h",
    )
    source = conversation_store.create_conversation(agent_id="ff3484a650590e134422ae11acaae3ac")
    conversation_store.append(
        source.id, [_user_message(f"s{i}", response_id="resp_1") for i in range(3)]
    )

    fork = conversation_store.fork_conversation(source.id, title="fork")

    # 3 items copied (dense positions 0..2) → allocator starts at 3.
    assert _stored_next_position(conversation_store, fork.id) == 3
    conversation_store.append(fork.id, [_user_message("after")])
    assert _stored_positions(conversation_store, fork.id) == [0, 1, 2, 3]


def test_fork_retry_reuses_prepared_ids_and_encoded_payloads(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fork retries replay inserts without repeating preparation hooks."""

    class RecordingStore(SqlAlchemyConversationStore):
        def __init__(self, uri: str) -> None:
            super().__init__(uri)
            self.decode_calls = 0
            self.encode_calls = 0

        def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
            self.decode_calls += 1
            return super()._decode_item_data_batch(stored)

        def _encode_item_data(self, data_json: str) -> str:
            self.encode_calls += 1
            return super()._encode_item_data(data_json)

    store = RecordingStore(db_uri)
    source = store.create_conversation()
    store.append(
        source.id,
        [_user_message("first", "resp_1"), _user_message("second", "resp_1")],
    )
    store.decode_calls = 0
    store.encode_calls = 0
    item_ids = iter(["1" * 32, "2" * 32])
    generated_ids: list[str] = []

    def generate_id(_item_type: str) -> str:
        item_id = next(item_ids)
        generated_ids.append(item_id)
        return item_id

    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.generate_item_id",
        generate_id,
    )
    retrying_ap_maker = _RetryOnceMaker(store._conv_session_immediate)
    store._conv_session_immediate = retrying_ap_maker

    fork = store.fork_conversation(source.id)

    assert retrying_ap_maker.attempts == 2
    # Copied payloads reuse the source's stored encoding verbatim (only
    # compaction payloads re-encode, and this source has none), so a retry
    # replays SQL alone: zero decode/encode hook calls on either attempt.
    assert store.decode_calls == 0
    assert store.encode_calls == 0
    assert generated_ids == ["1" * 32, "2" * 32]
    assert [item.id for item in store.list_items(fork.id).data] == generated_ids


def test_truncated_fork_seeds_next_position_from_copied_items(
    conversation_store: SqlAlchemyConversationStore,
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A truncated fork seeds the allocator from the count of the *copied*
    items, not the source length, so the shorter clone stays collision-free."""
    agent_store.create(
        agent_id="1e63c4993591d0eed8605bac4927a143",
        name="fork-trunc",
        bundle_location="1e63c4993591d0eed8605bac4927a143/h",
    )
    source = conversation_store.create_conversation(agent_id="1e63c4993591d0eed8605bac4927a143")
    conversation_store.append(
        source.id,
        [_user_message("a", "resp_1"), _user_message("b", "resp_1")],
    )
    conversation_store.append(
        source.id,
        [_user_message("c", "resp_2"), _user_message("d", "resp_2")],
    )

    fork = conversation_store.fork_conversation(source.id, up_to_response_id="resp_1")

    # Only resp_1's 2 items are copied → allocator starts at 2.
    assert _stored_positions(conversation_store, fork.id) == [0, 1]
    assert _stored_next_position(conversation_store, fork.id) == 2
    conversation_store.append(fork.id, [_user_message("after")])
    assert _stored_positions(conversation_store, fork.id) == [0, 1, 2]


def test_append_many_batches_stay_contiguous(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """End-to-end: many sequential appends produce a contiguous, gap-free
    position sequence and a counter equal to the item count — the invariant
    the maintained allocator must preserve across a long session (the
    scan-per-write pattern this replaces grew with that length)."""
    conv = conversation_store.create_conversation()
    total = 0
    for turn in range(25):
        conversation_store.append(
            conv.id,
            [_user_message(f"t{turn}-{i}", response_id=f"resp_{turn}") for i in range(3)],
        )
        total += 3

    assert _stored_positions(conversation_store, conv.id) == list(range(total))
    assert _stored_next_position(conversation_store, conv.id) == total
    listed = conversation_store.list_items(conv.id, limit=total)
    assert len(listed.data) == total


# ── Project membership and label deletion ────────────────


def test_delete_label_removes_only_target_key(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting the retired project label leaves other labels intact."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"omni_project": "X", "integrity": "1"})

    conversation_store.delete_label(conv.id, "omni_project")

    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    assert got.labels == {"integrity": "1"}


def test_delete_label_is_noop_when_absent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting a label that doesn't exist is a no-op, not an error."""
    conv = conversation_store.create_conversation()
    conversation_store.delete_label(conv.id, "omni_project")  # must not raise
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    assert got.labels == {}


def test_list_conversations_filters_by_project(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """Project names match first-class membership only."""
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    SqlAlchemyProjectStore(db_uri).create("a" * 32, "X", None)
    filed = conversation_store.create_conversation()
    other = conversation_store.create_conversation()
    conversation_store.create_conversation()  # unfiled

    conversation_store.set_conversation_project(filed.id, "a" * 32)
    conversation_store.set_conversation_project(other.id, "b" * 32)

    ids = {c.id for c in conversation_store.list_conversations(project="X").data}
    assert ids == {filed.id}


def test_list_conversations_empty_project_returns_unfiled(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``project=""`` returns only sessions with no project id (Unfiled)."""
    filed = conversation_store.create_conversation()
    unfiled = conversation_store.create_conversation()
    conversation_store.set_conversation_project(filed.id, "a" * 32)

    ids = {c.id for c in conversation_store.list_conversations(project="").data}
    assert unfiled.id in ids
    assert filed.id not in ids


def test_list_conversations_project_none_disables_filter(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``project=None`` (the default) returns filed and unfiled alike."""
    filed = conversation_store.create_conversation()
    unfiled = conversation_store.create_conversation()
    conversation_store.set_conversation_project(filed.id, "a" * 32)

    ids = {c.id for c in conversation_store.list_conversations().data}
    assert ids >= {filed.id, unfiled.id}


def test_set_conversation_project_files_and_unfiles(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch,
) -> None:
    """``set_conversation_project`` sets and clears first-class membership."""
    from omnigent.db.db_models import SqlPreference, current_workspace_id
    from omnigent.errors import OmnigentError

    project_id = "b" * 32
    conv = conversation_store.create_conversation()
    assert conv.project_id is None

    filed = conversation_store.set_conversation_project(conv.id, project_id)
    assert filed is True
    assert conversation_store.get_conversation(conv.id).project_id == project_id

    # Unfile.
    unfiled = conversation_store.set_conversation_project(conv.id, None)
    assert unfiled is True
    assert conversation_store.get_conversation(conv.id).project_id is None
    with Session(conversation_store._engine) as session:
        assert (
            session.get(SqlPreference, (current_workspace_id(), "__session_families__", conv.id))
            is None
        )

    standalone = conversation_store.get_conversation(conv.id)
    sibling = conversation_store.create_conversation()
    conversation_store.add_new_sibling(conv.id, sibling.id, user_id="alice")
    with monkeypatch.context() as patch:
        patch.setattr(conversation_store, "get_conversation", lambda _: standalone)
        with pytest.raises(OmnigentError, match="family changed"):
            conversation_store.set_conversation_project(conv.id, project_id)
    assert all(
        member.project_id is None for member in conversation_store.get_session_family(conv.id)
    )


@pytest.mark.parametrize("history_exists", [False, True])
def test_set_conversation_project_unknown_session_returns_false(
    conversation_store: SqlAlchemyConversationStore,
    history_exists: bool,
) -> None:
    """Filing a session without metadata updates nothing and returns ``False``."""
    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    session_id = "f" * 32
    if history_exists:
        conversation_store.create_conversation(conversation_id=session_id)
        with Session(conversation_store._engine) as session:
            metadata = session.get(SqlConversationMetadata, (current_workspace_id(), session_id))
            session.delete(metadata)
            session.commit()
    result = conversation_store.set_conversation_project(session_id, "b" * 32)
    assert result is False


def test_list_conversations_project_name_ignores_labels(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """Project labels do not file sessions or exclude them from unfiled."""
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    project_store = SqlAlchemyProjectStore(db_uri)
    # Single-user: null owner. The route passes owned_by=None to match.
    project = project_store.create("c" * 32, "Work", None)

    first_class = conversation_store.create_conversation(title="first-class")
    labelled = conversation_store.create_conversation(title="labelled")
    unfiled = conversation_store.create_conversation(title="unfiled")
    # The stale label shares the project name but conveys no membership.
    conversation_store.set_conversation_project(first_class.id, project.id)
    conversation_store.set_labels(labelled.id, {"omni_project": "Work"})

    members = conversation_store.list_conversations(project="Work", owned_by=None)
    assert {c.id for c in members.data} == {first_class.id}

    unfiled_page = conversation_store.list_conversations(project="", owned_by=None)
    unfiled_ids = {c.id for c in unfiled_page.data}
    assert unfiled.id in unfiled_ids
    assert first_class.id not in unfiled_ids
    assert labelled.id in unfiled_ids


def test_unfiled_page_probes_project_membership_by_session(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """Unfiled should not enumerate the whole workspace's project memberships."""
    store = conversation_store
    filed = store.create_conversation(project_id="a" * 32)
    loose = [store.create_conversation(labels={"omni_project": "Work"}) for _ in range(2)]
    _grant_search_access(db_uri, filed.id, *(c.id for c in loose))
    first = store.list_conversations(accessible_by=_SEARCHER, project="", limit=1)
    assert first.has_more
    with _capture_driver_sql(conversation_store) as queries:
        second = store.list_conversations(
            accessible_by=_SEARCHER, project="", limit=1, after=first.last_id
        )
    assert not second.has_more
    assert {c.id for c in first.data + second.data} == {c.id for c in loose}

    if store._conv_engine.dialect.name == "sqlite":
        [(statement, parameters)] = [(s, p) for s, p in queries if "ORDER BY" in s]
        plan = _explain_driver(store, statement, parameters)
        steps = plan.split(" | ")
        [metadata] = [step for step in steps if "omnigent_conversation_metadata" in step]
        assert not any("conversation_labels" in step for step in steps), plan
        assert "workspace_id=? AND id=?" in metadata, plan


@pytest.mark.parametrize("user_id", ["alice", "a" * 112])
def test_list_conversations_filters_by_pinned_label(
    conversation_store: SqlAlchemyConversationStore,
    user_id: str,
) -> None:
    """``list_conversations(pinned=True, pinned_owner=<user>)`` returns only the
    sessions THAT user has pinned — matched by their per-user
    ``omnigent.pinned.<user>`` label, not a shared key (see ``pinned_label_key``).
    Key-presence based (the value is the epoch-ms pin time). Another user's pin
    on the same session does not match; clearing the label drops it."""
    from omnigent.stores.conversation_store import pinned_label_key

    pinned = conversation_store.create_conversation(title="pinned")
    other = conversation_store.create_conversation(title="other")
    also_pinned_by_bob = conversation_store.create_conversation(title="bob's pin")
    # Alice pins one; Bob pins a different one — each under their own key.
    conversation_store.set_labels(pinned.id, {pinned_label_key(user_id): "1721760000000"})
    conversation_store.set_labels(
        also_pinned_by_bob.id, {pinned_label_key("bob"): "1721760000000"}
    )

    alice_page = conversation_store.list_conversations(pinned=True, pinned_owner=user_id)
    alice_ids = {c.id for c in alice_page.data}
    assert alice_ids == {pinned.id}
    # Bob's pin and the never-pinned row must not surface for Alice.
    assert also_pinned_by_bob.id not in alice_ids
    assert other.id not in alice_ids

    # Unpin (Alice's key deleted) removes it from her pinned filter.
    conversation_store.delete_label(pinned.id, pinned_label_key(user_id))
    assert conversation_store.list_conversations(pinned=True, pinned_owner=user_id).data == []

    conversation_store.add_new_sibling(pinned.id, other.id, user_id=user_id)
    conversation_store.set_family_pin(pinned.id, "1721760000001", user_id=user_id)
    assert {
        row.id
        for row in conversation_store.list_conversations(pinned=True, pinned_owner=user_id).data
    } == {pinned.id, other.id}
    conversation_store.set_family_pin(pinned.id, "", user_id=user_id)
    assert conversation_store.list_conversations(pinned=True, pinned_owner=user_id).data == []


@pytest.mark.parametrize("length", [105, 106, 112, 113, 128, 200])
@pytest.mark.parametrize("family", [False, True])
def test_pinned_label_key_fits_column_for_long_user_ids(length, family) -> None:
    from omnigent.stores.conversation_store import family_pinned_label_key, pinned_label_key

    key_for = family_pinned_label_key if family else pinned_label_key
    assert key_for("alice@example.com").endswith(".alice@example.com")
    key = key_for("u" * length)
    assert len(key) <= 128
    assert key == key_for("u" * length)
    assert key != key_for("v" * length)


def test_list_conversations_owned_by_excludes_shared_sessions(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """``owned_by`` on a project filter returns only sessions the user owns; a
    session shared with them (read grant) under the same project is excluded so
    it stays out of the owner-only project folder."""
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    mine = conversation_store.create_conversation()
    shared = conversation_store.create_conversation()
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    project = SqlAlchemyProjectStore(db_uri).create("a" * 32, "X", "alice@example.com")
    conversation_store.set_conversation_project(mine.id, project.id)
    conversation_store.set_conversation_project(shared.id, project.id)

    perms = SqlAlchemyPermissionStore(db_uri)
    for user in ("alice@example.com", "bob@example.com"):
        perms.ensure_user(user)
    perms.grant("alice@example.com", mine.id, 4)
    perms.grant("bob@example.com", shared.id, 4)
    perms.grant("alice@example.com", shared.id, 1)

    ids = {
        c.id
        for c in conversation_store.list_conversations(
            project="X", owned_by="alice@example.com"
        ).data
    }
    assert ids == {mine.id}


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
@pytest.mark.parametrize("owned_by", [None, "alice@example.com"])
@pytest.mark.parametrize("include_archived", [False, True])
def test_list_conversations_shared_only_returns_accessible_but_not_owned(
    request: pytest.FixtureRequest,
    store_fixture: str,
    owned_by: str | None,
    include_archived: bool,
) -> None:
    """``shared_only=True`` returns sessions Alice can access but does NOT own —
    i.e. sessions shared with her by another user. Her own sessions are excluded."""
    from omnigent.db.db_models import workspace_scope
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    conversation_store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)
    mine = conversation_store.create_conversation()
    shared_by_bob = conversation_store.create_conversation()
    shared_by_carol = conversation_store.create_conversation()
    managed_by_alice = conversation_store.create_conversation()
    archived = conversation_store.create_conversation()
    private = conversation_store.create_conversation()
    public = conversation_store.create_conversation()
    conversation_store.update_conversation(archived.id, archived=True)

    perms = SqlAlchemyPermissionStore(conversation_store.storage_location)
    for user in ("alice@example.com", "bob@example.com", "carol@example.com"):
        perms.ensure_user(user)
    # Alice owns "mine"
    perms.grant("alice@example.com", mine.id, 4)
    # Bob owns shared_by_bob and shares it with Alice (read)
    perms.grant("bob@example.com", shared_by_bob.id, 4)
    perms.grant("alice@example.com", shared_by_bob.id, 1)
    # Carol owns shared_by_carol and shares it with Alice (edit)
    perms.grant("carol@example.com", shared_by_carol.id, 4)
    perms.grant("alice@example.com", shared_by_carol.id, 2)
    perms.grant("carol@example.com", managed_by_alice.id, 4)
    perms.grant("alice@example.com", managed_by_alice.id, 3)
    perms.grant("bob@example.com", archived.id, 4)
    perms.grant("alice@example.com", archived.id, 1)
    perms.grant("bob@example.com", private.id, 4)
    perms.grant("bob@example.com", public.id, 4)
    perms.grant("__public__", public.id, 1)

    # The same keys in another workspace have the opposite ownership.
    with workspace_scope(17):
        for source, level in ((mine, 1), (shared_by_bob, 4)):
            conversation_store.create_conversation(conversation_id=source.id)
            perms.grant("alice@example.com", source.id, level)

    expected = {shared_by_bob.id, shared_by_carol.id, managed_by_alice.id}
    if include_archived:
        expected.add(archived.id)
    seen = []
    after = None
    for _ in range(len(expected)):
        page = conversation_store.list_conversations(
            accessible_by="alice@example.com",
            owned_by=owned_by,
            shared_only=True,
            include_archived=include_archived,
            limit=1,
            after=after,
        )
        seen.extend(c.id for c in page.data)
        if not page.has_more:
            break
        after = page.last_id
    assert not page.has_more
    assert len(seen) == len(set(seen)) == len(expected)
    assert set(seen) == expected
    with workspace_scope(17):
        other_page = conversation_store.list_conversations(
            accessible_by="alice@example.com", owned_by=owned_by, shared_only=True
        )
        assert [c.id for c in other_page.data] == [mine.id]


def test_list_conversations_shared_only_empty_when_no_shared_sessions(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """``shared_only=True`` returns an empty list when the user owns everything
    accessible to them (single-user / no sharing scenario)."""
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    mine = conversation_store.create_conversation()
    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user("alice@example.com")
    perms.grant("alice@example.com", mine.id, 4)

    result = conversation_store.list_conversations(
        accessible_by="alice@example.com",
        shared_only=True,
    )
    assert result.data == []


def test_list_conversations_archived_only_returns_only_archived(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``archived_only=True`` returns only archived sessions; active ones are excluded."""
    active = conversation_store.create_conversation()
    archived = conversation_store.create_conversation()
    conversation_store.update_conversation(archived.id, archived=True)

    result = conversation_store.list_conversations(archived_only=True, include_archived=True)
    ids = {c.id for c in result.data}
    assert archived.id in ids
    assert active.id not in ids


def test_live_state_columns_round_trip_without_bumping_updated_at(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The live-state writes persist and never touch ``updated_at``.

    ``updated_at`` drives sidebar ordering, so the tunnel replica's
    per-tunnel liveness stamps and per-transition status/pending writes
    must not reorder the list. Round-trips every live-state column:
    ``runner_last_seen`` (bulk by runner, cleared on disconnect),
    ``live_status`` (enum round-trip), ``pending_elicitation_count``,
    ``background_work_running``, ``blocked_on``.
    """
    from omnigent.stores.conversation_store import runner_seen_is_fresh

    conv_a = conversation_store.create_conversation(title="a")
    conv_b = conversation_store.create_conversation(title="b")
    other = conversation_store.create_conversation(title="other")
    assert conversation_store.set_runner_id(conv_a.id, "runner_live")
    assert conversation_store.set_runner_id(conv_b.id, "runner_live")
    assert conversation_store.set_runner_id(other.id, "runner_other")
    before = conversation_store.get_conversation(conv_a.id)
    assert before is not None

    # Bulk liveness stamp covers every session bound to the runner —
    # and only those.
    conversation_store.touch_runner_liveness(["runner_live"], now=1_000_000)
    connectivity = conversation_store.get_session_connectivity([conv_a.id, conv_b.id, other.id])
    assert connectivity[conv_a.id].runner_last_seen == 1_000_000
    assert connectivity[conv_b.id].runner_last_seen == 1_000_000
    assert connectivity[other.id].runner_last_seen is None

    # Freshness derivation: inside the TTL reads live, past it stale.
    assert runner_seen_is_fresh(1_000_000, now=1_000_089)
    assert not runner_seen_is_fresh(1_000_000, now=1_000_091)
    assert not runner_seen_is_fresh(None, now=1_000_000)

    # Graceful disconnect clears the stamp immediately.
    conversation_store.clear_runner_liveness("runner_live")
    connectivity = conversation_store.get_session_connectivity([conv_a.id])
    assert connectivity[conv_a.id].runner_last_seen is None

    # Status, pending count and background flag round-trip through the entity.
    assert before.background_work_running is None
    conversation_store.set_session_live_status(conv_a.id, "running")
    conversation_store.set_pending_elicitation_count(conv_a.id, 2)
    conversation_store.set_background_work_running(conv_a.id, True)
    updated = conversation_store.get_conversation(conv_a.id)
    assert updated is not None
    assert updated.live_status == "running"
    assert updated.pending_elicitation_count == 2
    assert updated.background_work_running is True
    # A guarded clear for another runner leaves the flag; one for the bound runner clears it.
    conversation_store.set_background_work_running(conv_a.id, False, runner_id="runner_other")
    kept = conversation_store.get_conversation(conv_a.id)
    assert kept is not None and kept.background_work_running is True
    # The runner reconnected at 2,000: a clear for "unseen since 2,000" keeps its report.
    conversation_store.touch_runner_liveness(["runner_live"], now=2_000)
    conversation_store.set_background_work_running(
        conv_a.id, False, runner_id="runner_live", unseen_since=2_000
    )
    kept = conversation_store.get_conversation(conv_a.id)
    assert kept is not None and kept.background_work_running is True
    conversation_store.set_background_work_running(
        conv_a.id, False, runner_id="runner_live", unseen_since=2_001
    )
    conversation_store.set_blocked_on(conv_a.id, "permission prompt")
    cleared = conversation_store.get_conversation(conv_a.id)
    assert cleared is not None and cleared.background_work_running is False
    assert cleared.blocked_on == "permission prompt"
    conversation_store.set_blocked_on(conv_a.id, None)
    unparked = conversation_store.get_conversation(conv_a.id)
    assert unparked is not None and unparked.blocked_on is None

    # None of the live-state writes moved updated_at.
    assert updated.updated_at == before.updated_at

    # Empty runner list is a no-op (no query, no error).
    conversation_store.touch_runner_liveness([], now=1)


def test_background_flag_keeps_the_newest_report_and_resets_with_the_runner(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    An older report never overwrites a newer one, and a runner change resets the flag.

    Only the bound runner reports the flag, so a session moved to another runner
    or unbound from one would otherwise keep the old runner's value forever.
    """
    conv = conversation_store.create_conversation(title="background")
    assert conversation_store.set_runner_id(conv.id, "runner_a")

    def flag() -> bool | None:
        current = conversation_store.get_conversation(conv.id)
        assert current is not None
        return current.background_work_running

    conversation_store.set_background_work_running(
        conv.id, True, runner_id="runner_a", reported_at=2_000
    )
    conversation_store.set_background_work_running(
        conv.id, False, runner_id="runner_a", reported_at=1_000
    )
    assert flag() is True
    conversation_store.set_background_work_running(
        conv.id, False, runner_id="runner_a", reported_at=3_000
    )
    assert flag() is False

    conversation_store.set_background_work_running(
        conv.id, True, runner_id="runner_a", reported_at=4_000
    )
    conversation_store.replace_runner_id(conv.id, "runner_b")
    assert flag() is None
    # The new runner's clock is not compared with the old one's.
    conversation_store.set_background_work_running(
        conv.id, True, runner_id="runner_b", reported_at=10
    )
    assert flag() is True

    conversation_store.clear_runner_id(conv.id)
    assert flag() is None

    conversation_store.set_background_work_running(conv.id, True, reported_at=5_000)
    assert conversation_store.set_runner_id(conv.id, "runner_c")
    assert flag() is None


def test_runner_change_resets_a_flag_stored_after_the_row_was_read(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A runner change resets a flag the old runner stored after the row was read.

    Without a row lock, as on MySQL and PostgreSQL, the old runner's report can
    commit between the store reading the session and writing the new runner.
    """
    from sqlalchemy.orm import object_session

    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod
    from omnigent.db.db_models import SqlConversationMetadata

    conv = conversation_store.create_conversation(title="background")
    assert conversation_store.set_runner_id(conv.id, "runner_a")
    bind_runner = store_mod._bind_runner
    table = SqlConversationMetadata.__table__

    def report_lands_then_bind(meta: SqlConversationMetadata, runner_id: str | None) -> None:
        # The old runner's report reaches the row, but not the copy already loaded.
        session = object_session(meta)
        assert session is not None
        session.execute(
            table.update()
            .where(table.c.workspace_id == meta.workspace_id, table.c.id == meta.id)
            .values(background_work_running=True, background_work_reported_at=4_000)
        )
        bind_runner(meta, runner_id)

    monkeypatch.setattr(store_mod, "_bind_runner", report_lands_then_bind)
    conversation_store.replace_runner_id(conv.id, "runner_b")
    monkeypatch.setattr(store_mod, "_bind_runner", bind_runner)

    moved = conversation_store.get_conversation(conv.id)
    assert moved is not None and moved.background_work_running is None
    conversation_store.set_background_work_running(
        conv.id, True, runner_id="runner_b", reported_at=10
    )
    reported = conversation_store.get_conversation(conv.id)
    assert reported is not None and reported.background_work_running is True


@pytest.mark.parametrize("deleted_host", [False, True])
def test_runner_reassignment_and_its_rollback_reset_the_background_flag(
    conversation_store: SqlAlchemyConversationStore, db_uri: str, deleted_host: bool
) -> None:
    """
    Moving a session to another host's runner, and moving it back, reset the flag.

    Each runner's reports are compared only with its own, so the new runner's
    first report is accepted whatever its time.
    """
    store = conversation_store
    host_id = "c" * 32
    hosts = HostStore(db_uri)
    hosts.register_managed_host(
        host_id=host_id,
        name="reassignment-host",
        user_id=RESERVED_USER_LOCAL,
        token="launch-token",
        provider="modal",
        sandbox_id="sandbox",
        token_expires_at=2_000_000_000,
    )
    store.create_conversation(
        runner_id="runner_b", host_id=host_id, workspace="/repo", git_branch="main"
    )
    target = store.create_conversation(runner_id="runner_a")
    store.set_background_work_running(target.id, True, runner_id="runner_a", reported_at=4_000)
    previous = store.get_conversation(target.id)
    assert previous is not None

    def flag() -> bool | None:
        current = store.get_conversation(target.id)
        assert current is not None
        return current.background_work_running

    store.reassign_runner_with_host(target.id, host_id, "runner_b", expected_runner_id="runner_a")
    assert flag() is None
    store.set_background_work_running(target.id, True, runner_id="runner_b", reported_at=10)
    assert flag() is True

    if deleted_host:
        hosts.delete_host(host_id)
    before_rollback = store.get_conversation(target.id)
    assert store.rollback_runner_reassignment(
        previous, expected_runner_id="runner_b", expected_host_id=host_id
    ) is (not deleted_host)
    if deleted_host:
        assert store.get_conversation(target.id) == before_rollback
        assert before_rollback is not None and before_rollback.host_id is None
        return
    assert flag() is None
    store.set_background_work_running(target.id, False, runner_id="runner_a", reported_at=1)
    assert flag() is False


def test_clear_runner_liveness_not_after_spares_a_newer_stamp(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """
    A ``not_after`` guard keeps a stamp another replica wrote after ours.

    The cross-replica disconnect check compares against THIS replica's own
    last stamp, so a clear scheduled before it learns of a reconnect
    elsewhere must never erase that replica's fresher write.
    """
    conv = conversation_store.create_conversation(title="newer-elsewhere")
    assert conversation_store.set_runner_id(conv.id, "runner_newer_elsewhere")

    conversation_store.touch_runner_liveness(["runner_newer_elsewhere"], now=2_000_000)
    conversation_store.clear_runner_liveness("runner_newer_elsewhere", not_after=1_000_000)

    connectivity = conversation_store.get_session_connectivity([conv.id])
    assert connectivity[conv.id].runner_last_seen == 2_000_000


def test_clear_runner_liveness_not_after_clears_an_equal_or_older_stamp(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A stamp at or before ``not_after`` still clears — the runner is really gone."""
    equal = conversation_store.create_conversation(title="equal-stamp")
    older = conversation_store.create_conversation(title="older-stamp")
    assert conversation_store.set_runner_id(equal.id, "runner_equal_stamp")
    assert conversation_store.set_runner_id(older.id, "runner_older_stamp")

    conversation_store.touch_runner_liveness(["runner_equal_stamp"], now=1_000_000)
    conversation_store.clear_runner_liveness("runner_equal_stamp", not_after=1_000_000)

    conversation_store.touch_runner_liveness(["runner_older_stamp"], now=999_000)
    conversation_store.clear_runner_liveness("runner_older_stamp", not_after=1_000_000)

    connectivity = conversation_store.get_session_connectivity([equal.id, older.id])
    assert connectivity[equal.id].runner_last_seen is None
    assert connectivity[older.id].runner_last_seen is None


def test_clear_runner_liveness_without_not_after_still_clears_unconditionally(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Omitting ``not_after`` preserves the pre-cross-replica unconditional clear."""
    conv = conversation_store.create_conversation(title="unconditional-clear")
    assert conversation_store.set_runner_id(conv.id, "runner_unconditional_clear")

    conversation_store.touch_runner_liveness(["runner_unconditional_clear"], now=2_000_000)
    conversation_store.clear_runner_liveness("runner_unconditional_clear")

    connectivity = conversation_store.get_session_connectivity([conv.id])
    assert connectivity[conv.id].runner_last_seen is None


def test_live_state_writes_via_chokepoint_land_in_scoped_workspace(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Live-state writes reach the row under a NON-zero workspace scope.

    Regression test for the cross-replica mirror silently no-oping on a
    multi-tenant replica. The ``session_live_state`` chokepoint enqueues
    each write on a background ``ThreadPoolExecutor``; the store filters
    every write ``WHERE workspace_id == current_workspace_id()``. A bare
    ``submit`` runs the worker at the default workspace (0), so on a
    non-zero-workspace request every ``UPDATE`` matches no rows and
    ``runner_last_seen`` / ``live_status`` / ``pending_elicitation_count``
    are never persisted — even though the read path (``to_thread``) is
    correctly scoped, so reads and writes disagree.

    This drives the writes through the real chokepoint (executor +
    ``copy_context``) inside ``workspace_scope(WS)`` and reads them back
    under the same scope. On the pre-fix code the reads return ``None`` /
    unchanged; with context propagation they observe the writes.
    """
    import time

    from omnigent.db.db_models import workspace_scope
    from omnigent.server import session_live_state

    ws = 987654  # any non-default (non-zero) workspace
    try:
        with workspace_scope(ws):
            conv = conversation_store.create_conversation(title="scoped")
            assert conversation_store.set_runner_id(conv.id, "runner_scoped")

            session_live_state.configure(conversation_store)
            session_live_state.touch_runner_liveness(["runner_scoped"])
            session_live_state.persist_live_status(conv.id, "running")
            session_live_state.persist_pending_count(conv.id, 3)

            # All three writes land on the chokepoint's ordered single-worker
            # executor, so poll the row (under the SAME scope) until ALL of
            # them are observed — not just the first. Waiting only on
            # ``runner_last_seen`` (the first enqueued) races the later two:
            # on a loaded runner the read can beat the ``live_status`` /
            # ``pending`` writes still queued behind it. On the buggy path the
            # writes land at workspace 0, so these stay None at workspace
            # ``ws`` and the wait times out into the assertions below.
            def _all_persisted() -> bool:
                conn = conversation_store.get_session_connectivity([conv.id]).get(conv.id)
                row = conversation_store.get_conversation(conv.id)
                return (
                    conn is not None
                    and conn.runner_last_seen is not None
                    and row is not None
                    and row.live_status == "running"
                    and row.pending_elicitation_count == 3
                )

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not _all_persisted():
                time.sleep(0.02)

            connectivity = conversation_store.get_session_connectivity([conv.id])
            assert connectivity[conv.id].runner_last_seen is not None, (
                "runner_last_seen not persisted under non-zero workspace — "
                "write ran at the default workspace (context not propagated)"
            )
            updated = conversation_store.get_conversation(conv.id)
            assert updated is not None
            assert updated.live_status == "running"
            assert updated.pending_elicitation_count == 3
    finally:
        session_live_state.configure(None)


# ── Item-data serialization seam ─────────────────────


def _stored_item_data(store: SqlAlchemyConversationStore, conversation_id: str) -> list[object]:
    """Raw, undecoded ``data`` column values for a conversation, in position
    order — what actually sits in the row before :func:`_to_item` decodes it."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationItem

    with store._conv_session("test_setup") as session:
        return list(
            session.execute(
                select(SqlConversationItem.data)
                .where(SqlConversationItem.conversation_id == conversation_id)
                .order_by(SqlConversationItem.position)
            ).scalars()
        )


def test_item_data_seam_default_stores_plaintext_json(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The default ``_encode_item_data`` is identity: the column holds plaintext
    JSON and reads round-trip unchanged (the seam is a no-op out of the box)."""
    conv = conversation_store.create_conversation()
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_seam",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "plaintext-marker"}]
                ),
            )
        ],
    )

    [stored] = _stored_item_data(conversation_store, conv.id)
    assert isinstance(stored, str)
    assert "plaintext-marker" in stored  # not encoded/encrypted

    [item] = conversation_store.list_items(conv.id).data
    assert item.data.content[0]["text"] == "plaintext-marker"


def test_item_data_seam_subclass_encodes_and_decodes(db_uri: str) -> None:
    """A subclass overriding the seam transforms ``data`` on write and reverses
    it on read: the row holds an opaque (base64) blob, yet reads round-trip.

    base64 is deliberately not valid item JSON, so a read that skipped
    ``_decode_item_data_batch`` would fail in ``json.loads`` — a clean round-trip
    proves both hooks are wired onto the write and read paths.

    The transform stays a ``str``: OSS maps ``data`` to a text column, and raw
    ``bytes`` round-trip there only under SQLite's dynamic typing — Postgres and
    MySQL stringify the bytes object (its ``repr``) and corrupt it. A subclass
    needing true bytes maps the column to a binary type and covers it in that
    store's own tests.
    """
    import base64

    class _Base64ItemDataStore(SqlAlchemyConversationStore):
        def _encode_item_data(self, data_json: str) -> str:
            return base64.b64encode(data_json.encode("utf-8")).decode("ascii")

        def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
            return [base64.b64decode(s).decode("utf-8") for s in stored]

    store = _Base64ItemDataStore(db_uri)
    conv = store.create_conversation()
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_enc",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "secret-payload"}]
                ),
            )
        ],
    )

    # Stored form is the opaque transform, not the plaintext JSON.
    [stored] = _stored_item_data(store, conv.id)
    assert "secret-payload" not in str(stored)
    assert "secret-payload" in base64.b64decode(stored).decode("utf-8")

    # Reads reverse the transform and recover the entity.
    [item] = store.list_items(conv.id).data
    assert item.data.content[0]["text"] == "secret-payload"


@pytest.mark.parametrize("operation", ["get_item", "list_items", "latest_messages"])
@pytest.mark.parametrize("decoded_result", ["items", "exception", "invalid_json", "wrong_count"])
def test_item_reads_release_connection_before_decoding(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    decoded_result: str,
) -> None:
    """An external decoder must not occupy the read pool while it processes a page."""
    import base64

    from sqlalchemy.pool import QueuePool

    from omnigent.db.utils import create_small_pool_engine, make_named_managed_session_maker
    from omnigent.entities import ConversationItem

    store = SqlAlchemyConversationStore(db_uri)
    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=0.1)
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    store._conv_session = make_named_managed_session_maker(
        engine, query_name_prefix="omnigent.conversation_store"
    )
    monkeypatch.setattr(
        store,
        "_encode_item_data",
        lambda data: base64.b64encode(data.encode()).decode("ascii"),
    )
    try:
        conversation = store.create_conversation()
        persisted = store.append(
            conversation.id,
            [
                _message(f"encoded message {index}").model_copy(
                    update={"created_by": "reader@example.test", "status": "incomplete"}
                )
                for index in range(3)
            ],
        )
        decode_calls: list[list[str]] = []
        decode_error = RuntimeError("payload decoder unavailable")

        def decode(stored: list[str]) -> list[str]:
            decode_calls.append(stored)
            assert pool.checkedout() == 0
            with engine.connect() as connection:
                assert not connection.in_transaction()
            if decoded_result == "exception":
                raise decode_error
            if decoded_result == "invalid_json":
                return ["not JSON"] * len(stored)
            if decoded_result == "wrong_count":
                return []
            return [base64.b64decode(value).decode() for value in stored]

        monkeypatch.setattr(store, "_decode_item_data_batch", decode)

        def read() -> list[ConversationItem]:
            if operation == "get_item":
                item = store.get_item(conversation.id, persisted[1].id)
                assert item is not None
                return [item]
            if operation == "list_items":
                page = store.list_items(
                    conversation.id, after=persisted[0].id, limit=1, type="message"
                )
                assert (page.first_id, page.last_id, page.has_more) == (
                    persisted[1].id,
                    persisted[1].id,
                    True,
                )
                return page.data
            result = store.list_latest_message_items_for_conversations(
                [conversation.id, conversation.id, "ab" * 16], per_conversation_limit=2
            )
            assert list(result) == [conversation.id, "ab" * 16]
            assert result["ab" * 16] == []
            return result[conversation.id]

        expected = (
            list(reversed(persisted[1:])) if operation == "latest_messages" else persisted[1:2]
        )
        with recorded_statements(engines=[engine]) as statements:
            if decoded_result == "items":
                assert read() == expected
            else:
                error_type = {
                    "exception": RuntimeError,
                    "invalid_json": json.JSONDecodeError,
                    "wrong_count": ValueError,
                }[decoded_result]
                with pytest.raises(error_type) as raised:
                    read()
                if decoded_result == "exception":
                    assert raised.value is decode_error
        assert pool.checkedout() == 0
        assert len(decode_calls) == 1
        assert len(decode_calls[0]) == len(expected)
        selects = [
            statement
            for statement in statements
            if statement.lstrip().upper().startswith("SELECT")
        ]
        assert len(selects) == (2 if operation == "list_items" else 1), statements
        assert not any(is_write_statement(statement) for statement in statements)
    finally:
        engine.dispose()


def test_item_search_text_seam_redirects_persisted_value(db_uri: str) -> None:
    """The ``_item_search_text`` hook controls what lands in ``search_text``.

    (Returning ``None`` from the hook — to skip the column on a schema that
    omits it — is exercised by such a backend; the OSS SQLite schema keeps
    ``search_text`` NOT NULL, so this asserts the string-returning path.)
    """
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationItem

    class _CustomSearchTextStore(SqlAlchemyConversationStore):
        def _item_search_text(self, item: NewConversationItem) -> str:
            return "custom-search-text"

    store = _CustomSearchTextStore(db_uri)
    conv = store.create_conversation()
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_st",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "body text"}]
                ),
            )
        ],
    )

    with store._conv_session("test_setup") as session:
        stored = list(
            session.execute(
                select(SqlConversationItem.search_text).where(
                    SqlConversationItem.conversation_id == conv.id
                )
            ).scalars()
        )
    assert stored == ["custom-search-text"]


def _acl_perms(db_uri: str):
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    perms = SqlAlchemyPermissionStore(db_uri)
    for user in ("alice@example.com", "bob@example.com"):
        perms.ensure_user(user)
    return perms


def _spread_created_at(store: SqlAlchemyConversationStore, ids: list[str]) -> None:
    """Give *ids* strictly decreasing ``created_at`` values, newest first.

    Conversations created in the same second tie on ``created_at``, and the
    tiebreaker differs by dialect (SQLite ``rowid`` = insertion order,
    PostgreSQL the random uuid ``id``), so any order-sensitive assertion
    must not depend on creation order. Spreading the timestamps makes the
    expected order identical on every dialect.
    """
    from sqlalchemy import update as sa_update

    from omnigent.db.db_models import SqlConversation as _Conv

    base = 2_000_000_000
    with store._conv_session("test_setup") as session:
        for offset, conv_id in enumerate(ids):
            session.execute(
                sa_update(_Conv)
                .where(_Conv.id == conv_id)
                .values(created_at=base - offset, updated_at=base - offset)
            )


@contextlib.contextmanager
def _capture_conversation_selects(store: SqlAlchemyConversationStore):
    """Capture the SELECT statements the store emits against conversations.

    Yields a list that receives the actual SQLAlchemy clause elements, so a
    plan test can re-compile the STORE'S OWN statement with literal binds
    instead of hand-writing SQL that may omit predicates the planner sees.
    """
    from sqlalchemy import event as sa_event

    captured: list[object] = []

    def _on_before_execute(conn, clauseelement, multiparams, params, execution_options):
        text = str(clauseelement)
        if text.lstrip().upper().startswith("SELECT") and "FROM conversations" in text:
            captured.append(clauseelement)

    sa_event.listen(store._conv_engine, "before_execute", _on_before_execute)
    try:
        yield captured
    finally:
        sa_event.remove(store._conv_engine, "before_execute", _on_before_execute)


@contextlib.contextmanager
def _capture_driver_sql(store: SqlAlchemyConversationStore):
    """Capture (statement, parameters) as the DBAPI sees them.

    Plan tests need the driver-level form: the cursor binds a 16-byte
    identifier, which cannot be rendered as a SQL literal, and re-binding raw
    Python values to a ``text()`` EXPLAIN skips the type decorator — the exact
    trap that made the first row-values attempt fail only on PostgreSQL.
    Capturing the adapted parameters lets EXPLAIN run the real statement.
    """
    from sqlalchemy import event as sa_event

    captured: list[tuple[str, object]] = []

    def _on(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM conversations" in statement:
            captured.append((statement, parameters))

    sa_event.listen(store._conv_engine, "before_cursor_execute", _on)
    try:
        yield captured
    finally:
        sa_event.remove(store._conv_engine, "before_cursor_execute", _on)


def _explain_driver(store: SqlAlchemyConversationStore, statement: str, parameters: object) -> str:
    """``EXPLAIN`` the exact statement+parameters the store executed.

    Returns the plan as one string: PostgreSQL JSON, or SQLite's
    ``EXPLAIN QUERY PLAN`` rows joined.
    """
    dialect = store._conv_engine.dialect.name
    with store._conv_session("test_setup") as session:
        conn = session.connection()
        if dialect == "postgresql":
            conn.exec_driver_sql("ANALYZE conversations")
            conn.exec_driver_sql("ANALYZE session_permissions")
            raw = conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters
            ).scalar_one()
            return json.dumps(raw if isinstance(raw, (list, dict)) else json.loads(raw))
        rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
    return " | ".join(str(row) for row in rows)


def _explain_json(store: SqlAlchemyConversationStore, sql: str, analyze: bool = False) -> str:
    """Return a PostgreSQL plan for *sql* as a JSON string (ANALYZE first)."""
    from sqlalchemy import text as sql_text

    with store._conv_session("test_setup") as session:
        session.execute(sql_text("ANALYZE conversations"))
        session.execute(sql_text("ANALYZE session_permissions"))
        prefix = "EXPLAIN (ANALYZE, FORMAT JSON) " if analyze else "EXPLAIN (FORMAT JSON) "
        raw = session.execute(sql_text(prefix + sql)).scalar_one()
    return json.dumps(raw if isinstance(raw, (list, dict)) else json.loads(raw))


def _bulk_seed_conversations_and_grants(
    store: SqlAlchemyConversationStore,
    user_id: str,
    *,
    count: int,
    granted_ratio: float,
    tie_size: int = 1,
) -> None:
    """Insert *count* conversations (and grants for a fraction of them).

    Core bulk inserts, not per-row store calls, so a plan test can reach a
    realistic row count without a slow fixture.

    :param tie_size: How many rows share one ``created_at`` value. The
        default of 1 gives every row a distinct timestamp; a larger value
        creates ties, which is what makes the cursor's tiebreaker term
        load-bearing (without ties, dropping it changes nothing).
    """
    import uuid as _uuid

    from sqlalchemy import insert as sa_insert

    from omnigent.db.db_models import SqlConversation as _Conv
    from omnigent.db.db_models import SqlSessionPermission as _Perm

    base = 1_900_000_000
    conv_rows = []
    perm_rows = []
    for i in range(count):
        cid = _uuid.uuid4().hex
        stamp = base + i // tie_size
        conv_rows.append(
            {
                "workspace_id": 0,
                "id": cid,
                "created_at": stamp,
                "updated_at": stamp,
                "title": f"seed-{i}",
                "parent_conversation_id": None,
                "root_conversation_id": cid,
                "next_position": 0,
                # The endpoint filters has_agent_id=True, so an all-NULL
                # agent_id seed would exclude every row and the plan under
                # test would never be the plan production runs.
                "agent_id": _uuid.uuid4().hex,
                "archived": i % 5 == 0,
            }
        )
        if i < int(count * granted_ratio):
            perm_rows.append(
                {
                    "workspace_id": 0,
                    "user_id": user_id,
                    "conversation_id": cid,
                    "level": 4,
                }
            )
    with store._conv_session("test_setup") as session:
        session.execute(sa_insert(_Conv), conv_rows)
    with store._session("test_setup") as session:
        session.execute(sa_insert(_Perm), perm_rows)


@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
@pytest.mark.parametrize("shared_only", [False, True])
def test_list_conversations_accessible_and_owned_intersect(
    request: pytest.FixtureRequest, store_fixture: str, shared_only: bool
) -> None:
    """Different users' access and ownership must consult distinct grants,
    for both intersection and shared-only subtraction."""
    conversation_store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)
    owned_by_alice = conversation_store.create_conversation(title="owned-by-alice")
    owned_by_bob = conversation_store.create_conversation(title="owned-by-bob")
    alice_reads_bob_owns = conversation_store.create_conversation(title="alice-reads-bob-owns")
    # Both can read it and NEITHER owns it: it satisfies the intersection only
    # if owned_by stops requiring owner level.
    both_read_neither_owns = conversation_store.create_conversation(title="both-read")
    perms = _acl_perms(conversation_store.storage_location)
    perms.grant("alice@example.com", owned_by_alice.id, 4)
    perms.grant("bob@example.com", owned_by_bob.id, 4)
    perms.grant("alice@example.com", alice_reads_bob_owns.id, 1)
    perms.grant("bob@example.com", alice_reads_bob_owns.id, 4)
    perms.grant("alice@example.com", both_read_neither_owns.id, 1)
    perms.grant("bob@example.com", both_read_neither_owns.id, 1)

    ids = {
        c.id
        for c in conversation_store.list_conversations(
            accessible_by="alice@example.com",
            owned_by="bob@example.com",
            shared_only=shared_only,
        ).data
    }
    assert ids == (
        {owned_by_alice.id, both_read_neither_owns.id}
        if shared_only
        else {alice_reads_bob_owns.id}
    )


@pytest.mark.parametrize("shared_only", [False, True])
def test_single_db_acl_uses_exists_pushdown_not_prefetch(
    conversation_store: SqlAlchemyConversationStore, db_uri: str, shared_only: bool
) -> None:
    """The same user's access and ownership use one correlated permission probe,
    without a standalone prefetch or an ID round trip through Python."""
    assert conversation_store._conv_engine is conversation_store._engine

    conv = conversation_store.create_conversation(title="mine")
    shared = conversation_store.create_conversation(title="shared")
    perms = _acl_perms(db_uri)
    perms.grant("alice@example.com", conv.id, 4)
    perms.grant("alice@example.com", shared.id, 2)
    perms.grant("bob@example.com", shared.id, 4)

    with _capture_driver_sql(conversation_store) as statements:
        result = conversation_store.list_conversations(
            accessible_by="alice@example.com",
            owned_by="alice@example.com",
            shared_only=shared_only,
        )

    assert {c.id for c in result.data} == {shared.id if shared_only else conv.id}
    perm_stmts = [sql for sql, _ in statements if "session_permissions" in sql]
    # The permission table appears only inside the conversations query
    # (as EXISTS subqueries) — never as its own prefetch SELECT.
    assert len(perm_stmts) == 1
    assert "FROM conversations" in perm_stmts[0]
    assert "EXISTS" in perm_stmts[0]
    assert perm_stmts[0].count("FROM session_permissions") == 1


def test_list_conversations_acl_with_cursor_pagination(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """Cursor pagination composes with the ACL filter: walking every page
    yields exactly the granted rows (no leak, no overlap, none lost), and a
    NON-granted conversation used as the cursor is rejected as stale, since
    paging from it would compare its sort key against the caller's rows.

    Owns the ACL-vs-cursor COMPOSITION: removing the filter (``needs_meta_filter
    = False``) fails here, because the ungranted rows appear. It deliberately
    does NOT own the pushdown — disabling it falls back to the id prefetch,
    which must return identical rows on split binds, so this test passing
    under that mutation is the contract working. The pushdown is pinned by
    the statement-shape and plan guards below.
    """
    convs = [conversation_store.create_conversation(title=f"c{i}") for i in range(6)]
    # Newest first: c0, c1, ... c5. Deterministic on every dialect.
    _spread_created_at(conversation_store, [c.id for c in convs])
    granted = {c.id for c in (convs[0], convs[1], convs[4], convs[5])}
    perms = _acl_perms(db_uri)
    for conv_id in granted:
        perms.grant("alice@example.com", conv_id, 4)

    # Full walk in pages of 2 must reproduce exactly the granted set.
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(10):  # bounded; 4 rows / 2 per page = 2 pages
        page = conversation_store.list_conversations(
            accessible_by="alice@example.com", limit=2, after=cursor
        )
        seen.extend(c.id for c in page.data)
        if not page.has_more:
            break
        cursor = page.last_id
    assert len(seen) == len(set(seen)), f"pages overlap: {seen}"
    assert set(seen) == granted
    assert seen == [convs[0].id, convs[1].id, convs[4].id, convs[5].id]

    # A non-granted conversation (c2, positioned between granted rows) as the
    # cursor fails like a deleted one rather than positioning the page.
    with pytest.raises(StaleCursorError):
        conversation_store.list_conversations(
            accessible_by="alice@example.com", limit=10, after=convs[2].id
        )


@pytest.mark.parametrize("sort_by", ["updated_at", "created_at"])
@pytest.mark.parametrize("direction", ["after", "before"])
@pytest.mark.parametrize("scope", ["accessible_by", "owned_by"])
@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
def test_list_cursor_on_ungranted_session_reveals_nothing(
    request: pytest.FixtureRequest, store_fixture: str, scope: str, direction: str, sort_by: str
) -> None:
    """A cursor naming another user's private session can't position a page.

    Otherwise which of the caller's own sessions come back would reveal how the
    private session's sort key compares with theirs.
    """
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)
    perms = _acl_perms(store._engine.url.render_as_string(hide_password=False))
    # A read grant is enough to page an accessible listing; owned listings need ownership.
    caller_level = LEVEL_READ if scope == "accessible_by" else LEVEL_OWNER
    probes = [store.create_conversation(title=title) for title in ("first probe", "second probe")]
    for probe in probes:
        perms.grant("alice@example.com", probe.id, caller_level)
    secret = store.create_conversation(title="secret")
    perms.grant("bob@example.com", secret.id, LEVEL_OWNER)

    def _page(**cursor: str) -> list[str]:
        return [
            c.id
            for c in store.list_conversations(
                **{scope: "alice@example.com"},  # type: ignore[arg-type]
                **cursor,  # type: ignore[arg-type]
                sort_by=sort_by,
                order="asc",
            ).data
        ]

    with pytest.raises(StaleCursorError):
        _page(**{direction: secret.id})
    # The caller's own cursors still page.
    first, second = _page()
    if direction == "after":
        assert _page(after=first) == [second]
    else:
        assert _page(before=second) == [first]


_PLAN_SEED_ROWS = 5_000
"""Rows seeded for the plan tests.

At a few hundred rows PostgreSQL correctly prefers a sequential scan, so a
plan assertion there measures the planner's choice for a toy table rather than
the production one. The index/range behaviour under test only appears once the
table is large enough for an index plan to be the rational choice.
"""


def test_seeded_acl_pushdown_cursor_plans_and_deep_pagination(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """
    ACL and cursor contracts against a realistically sized table.

    Two contracts share one seed because seeding is the expensive part:

    1. The default listing pushes the ACL into a correlated EXISTS, with no id
       round-trip through Python.
    2. The cursor predicate is emitted as a row-values comparison, which
       PostgreSQL can use as an index RANGE condition when the sort has a
       compatible index. The equivalent
       ``ts < :ts OR (ts = :ts AND id < :id)`` form is left as a residual
       filter, so a deep cursor reads and discards every row above it, at a
       cost that grows with cursor depth. MySQL is the reverse: it filters on
       the row values and seeks on the expanded form, so there the expanded
       form is the one asserted.

    The SQL shape is asserted for both sort columns. The PLAN assertion is
    limited to ``updated_at``, which has an existing compatible index; a
    ``created_at`` plan may rationally sort or hash-join without one. EXPLAIN
    uses the driver form because the cursor binds a 16-byte identifier that
    cannot be written as a SQL literal, and re-binding raw values to a
    ``text()`` EXPLAIN skips the type decorator — the exact trap that made the
    first row-values attempt fail only on PostgreSQL.

    Plan assertions are dialect-specific by nature (PostgreSQL EXPLAIN JSON,
    SQLite EXPLAIN QUERY PLAN). MySQL gets the SQL-shape assertions without
    them; other dialects keep the behavioural coverage from the cursor-walk
    and row-set tests, which run everywhere.
    """
    if conversation_store._conv_engine.dialect.name not in ("postgresql", "sqlite", "mysql"):
        pytest.skip("SQL-shape assertions are written for PostgreSQL, SQLite and MySQL")
    _acl_perms(db_uri)
    # Tied timestamps: with one row per timestamp the cursor's tiebreaker term
    # is decorative and dropping it loses nothing, so the walk below could not
    # tell a correct cursor from a broken one.
    _bulk_seed_conversations_and_grants(
        conversation_store,
        "alice@example.com",
        count=_PLAN_SEED_ROWS,
        # Half the workspace granted: a selective ACL is what production
        # looks like, and an all-granted table lets the planner ignore the
        # permission side entirely.
        granted_ratio=0.5,
        tie_size=4,
    )
    dialect = conversation_store._conv_engine.dialect.name

    def _plan_of(driver_captured: list[tuple[str, object]], sort_by: str) -> str:
        order_by = f"order by conversations.{sort_by}"
        statement, parameters = next(
            (st, pr)
            for st, pr in driver_captured
            if order_by in st.lower() and "limit" in st.lower()
        )
        return _explain_driver(conversation_store, statement, parameters)

    def _index_conds_and_filtered(plan: str) -> tuple[list[str], list[int]]:
        flat: list[dict[str, object]] = []

        def _walk(node: dict[str, object]) -> None:
            flat.append(node)
            for child in node.get("Plans", []) or []:
                _walk(child)

        for entry in json.loads(plan):
            _walk(entry["Plan"])
        return (
            [str(n.get("Index Cond", "")) for n in flat if "Index Cond" in n],
            [int(n.get("Rows Removed by Filter", 0) or 0) for n in flat],
        )

    # ── 1. default listing: ACL pushdown ────────────────────────────────
    with _capture_conversation_selects(conversation_store) as clauses:
        page = conversation_store.list_conversations(
            limit=20,
            accessible_by="alice@example.com",
            has_agent_id=True,
            kind="default",
            sort_by="created_at",
            order="desc",
        )
    assert page.data, "seed must produce visible rows or the plan is not the real one"
    # On the uncompiled statement: without the pushdown the ACL becomes a
    # materialized list of binary ids, and anything that renders it dies before
    # reaching this assertion.
    assert "EXISTS" in str(clauses[0]).upper(), str(clauses[0])

    # ── 2. deep cursor: row values and indexed updated_at range ─────────
    # A DEEP cursor with a NORMAL page size — the shape that distinguishes an
    # index range condition from a residual filter. Asking for half the table
    # in one page makes a sequential scan the planner's rational choice, and
    # the plan would then say nothing about the predicate.
    #
    # ALL FOUR branches are explained, not just descending ``after``. The
    # rewrite changed both directions and both orders, and the four produce
    # different predicates; pinning one of them let the residual OR form be
    # restored for the other three with every test still green. Behavioural
    # equality cannot see this — the OR form returns the same rows, just by
    # reading and discarding everything above the cursor.
    baseline = conversation_store.list_conversations(
        accessible_by="alice@example.com",
        limit=_PLAN_SEED_ROWS * 2,
        has_agent_id=True,
        kind="default",
        sort_by="created_at",
        order="desc",
    )
    assert not baseline.has_more, "baseline must be a single complete page"
    expected_ids = [c.id for c in baseline.data]
    deep = int(len(expected_ids) * 0.7)

    tiebreaker_col = conversation_store._tiebreaker_col
    # The tiebreaker column is dialect-chosen (SQLite rowid = insertion order,
    # otherwise the uuid id) — assert against the store's own choice rather
    # than hard-coding one dialect's spelling.
    tiebreaker = str(getattr(tiebreaker_col, "expression", tiebreaker_col))

    first = None
    second = None
    for sort_by in ("created_at", "updated_at"):
        for order in ("desc", "asc"):
            for direction in ("after", "before"):
                page = conversation_store.list_conversations(
                    accessible_by="alice@example.com",
                    limit=deep,
                    has_agent_id=True,
                    kind="default",
                    sort_by=sort_by,
                    order=order,
                )
                assert page.has_more, "seed must be deeper than one page"
                cursor_id = page.data[-1].id
                with _capture_conversation_selects(conversation_store) as clauses:
                    with _capture_driver_sql(conversation_store) as driver_captured:
                        cursor_page = conversation_store.list_conversations(
                            accessible_by="alice@example.com",
                            limit=20,
                            has_agent_id=True,
                            kind="default",
                            sort_by=sort_by,
                            order=order,
                            **{direction: cursor_id},
                        )
                where = f"{sort_by}/{order}/{direction}"
                if sort_by == "updated_at" and dialect != "mysql":
                    # With the existing compatible index, the row value must
                    # become a range condition rather than a residual filter.
                    cursor_plan = _plan_of(driver_captured, sort_by)
                    if dialect == "postgresql":
                        index_conds, rows_filtered = _index_conds_and_filtered(cursor_plan)
                        assert any(sort_by in c and "id" in c for c in index_conds), (
                            where,
                            cursor_plan,
                        )
                        assert all(r == 0 for r in rows_filtered), (where, cursor_plan)
                    else:
                        assert "USING INDEX" in cursor_plan, (where, cursor_plan)
                        assert "SCAN conversations" not in cursor_plan, (where, cursor_plan)

                # Then the emitted spelling, as a description of what produced
                # that plan. ``after`` in a descending scan compares "<";
                # every other combination flips one of the two.
                # Skip the cursor point lookup, which also mentions ``sort_by``:
                # only the paged listing carries an ORDER BY.
                listing = next(
                    (c for c in clauses if sort_by in str(c) and "ORDER BY" in str(c)),
                    clauses[0],
                )
                descending_scan = (order == "desc") if direction == "after" else (order == "asc")
                comparison = "<" if descending_scan else ">"
                emitted = " ".join(str(listing).split())
                if dialect == "mysql":
                    assert re.search(
                        rf"conversations\.{sort_by} {comparison} :\w+ OR "
                        rf"conversations\.{sort_by} = :\w+ AND "
                        rf"{re.escape(tiebreaker)} {comparison} :\w+",
                        emitted,
                    ), (where, tiebreaker, emitted)
                    assert f"(conversations.{sort_by}, " not in emitted, (where, emitted)
                else:
                    assert f"(conversations.{sort_by}, {tiebreaker}) {comparison}" in emitted, (
                        where,
                        tiebreaker,
                        emitted,
                    )

                # Keep the descending created_at/after pages for the walk below.
                if sort_by == "created_at" and order == "desc" and direction == "after":
                    first, second = page, cursor_page

    assert first is not None and second is not None

    # ── 3. behaviour: deep pagination loses and duplicates nothing ──────
    first_ids = [c.id for c in first.data]
    second_ids = [c.id for c in second.data]
    assert not set(first_ids) & set(second_ids), "cursor pages overlap"
    # Non-overlap alone only proves no DUPLICATES. A cursor that skips rows —
    # the failure mode of a wrong tiebreaker or a strict-vs-inclusive boundary
    # slip — also produces non-overlapping pages, so compare the paged walk to
    # the single-shot result.
    walked: list[str] = []
    after: str | None = None
    while True:
        walk_page = conversation_store.list_conversations(
            accessible_by="alice@example.com",
            limit=500,
            after=after,
            has_agent_id=True,
            kind="default",
            sort_by="created_at",
            order="desc",
        )
        walked.extend(c.id for c in walk_page.data)
        if not walk_page.has_more or walk_page.last_id is None:
            break
        after = walk_page.last_id
    assert len(walked) == len(set(walked)), "paged walk returned a row twice"
    assert walked == expected_ids, (
        f"paged walk lost or reordered rows: {len(walked)} of {len(expected_ids)}"
    )


@pytest.mark.parametrize("order", ["desc", "asc"])
@pytest.mark.parametrize("sort_by", ["created_at", "updated_at"])
def test_cursor_pages_forward_and_backward_in_both_orders(
    conversation_store: SqlAlchemyConversationStore, db_uri: str, sort_by: str, order: str
) -> None:
    """
    ``before`` is the same rewritten predicate as ``after``, in reverse.

    The row-values rewrite changed both directions and both sort columns, but
    coverage only ever exercised descending ``after``. Tied timestamps are
    seeded so the tiebreaker term decides page boundaries, which is where a
    direction mix-up shows up: paging forward and then back must return the
    same rows, in the same order.
    """
    _acl_perms(db_uri)
    _bulk_seed_conversations_and_grants(
        conversation_store, "alice@example.com", count=40, granted_ratio=1.0, tie_size=4
    )

    def _page(**kwargs: object) -> list[str]:
        return [
            c.id
            for c in conversation_store.list_conversations(
                accessible_by="alice@example.com",
                has_agent_id=True,
                kind="default",
                sort_by=sort_by,
                order=order,
                **kwargs,  # type: ignore[arg-type]
            ).data
        ]

    full = _page(limit=100)
    assert len(full) > 12, "seed must cover several pages"

    # Forward from a mid-list cursor.
    forward = _page(limit=6, after=full[5])
    assert forward == full[6:12], (forward, full[:14])

    # ``before`` narrows to the rows preceding the cursor while keeping the
    # same ORDER BY, so the whole prefix comes back in listing order and LIMIT
    # takes it from the start — not the rows nearest the cursor. Both halves
    # are asserted: the full prefix pins the boundary (exclusive, correct
    # direction), the limited page pins which end LIMIT cuts.
    assert _page(limit=100, before=full[12]) == full[:12], full[:14]
    assert _page(limit=6, before=full[12]) == full[:6], full[:14]


# ── Idempotent append (stable_id) ─────────────────────


def test_append_with_stable_id_is_idempotent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A re-append under the same stable id returns the stored item once.

    The retry contract for at-least-once producers (transcript
    forwarders): a timed-out POST's disposition is unknown, so the same
    item may arrive again — and concurrent forwarders tailing one
    transcript derive the same stable id for the same record.
    """
    conv = conversation_store.create_conversation()
    stable = "ab" * 16
    item = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
        stable_id=stable,
    )
    [first] = conversation_store.append(conv.id, [item])
    assert first.id == stable
    assert first.deduplicated is False

    [second] = conversation_store.append(conv.id, [item])
    assert second.id == stable
    assert second.deduplicated is True

    page = conversation_store.list_items(conv.id)
    assert [i.id for i in page.data if i.id == stable] == [stable]


@pytest.mark.parametrize("reject_ambiguous", [False, True])
def test_get_item_returns_the_persisted_item_or_none(
    conversation_store: SqlAlchemyConversationStore,
    reject_ambiguous: bool,
) -> None:
    """``get_item`` is the point lookup the native mirror path uses to spot a retry."""
    from sqlalchemy.exc import MultipleResultsFound

    from omnigent.db.db_models import SqlConversationItem, current_workspace_id

    conv = conversation_store.create_conversation()
    stable = "cd" * 16
    item = NewConversationItem(
        type="message",
        response_id="resp_y",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
        stable_id=stable,
    )
    assert conversation_store.get_item(conv.id, stable, reject_ambiguous=reject_ambiguous) is None

    [persisted] = conversation_store.append(conv.id, [item])

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        found = conversation_store.get_item(conv.id, stable, reject_ambiguous=reject_ambiguous)
    [item_read] = [sql for sql in statements if "FROM conversation_items" in sql]
    if reject_ambiguous:
        assert "ORDER BY conversation_items.created_at" in item_read and "LIMIT" in item_read
    else:
        assert "ORDER BY" not in item_read and "LIMIT" not in item_read
    assert found is not None
    assert found.id == persisted.id
    assert isinstance(found.data, MessageData)
    assert found.data.content == [{"type": "input_text", "text": "hi"}]
    other = conversation_store.create_conversation()
    assert conversation_store.get_item(other.id, stable, reject_ambiguous=reject_ambiguous) is None
    boundary = conversation_store.transcript_boundary_after_item(conv.id, stable)
    assert boundary is not None
    conversation_store.append(conv.id, [item.model_copy(update={"stable_id": None})])
    assert conversation_store.transcript_boundary_after_item(conv.id, stable) == boundary
    assert conversation_store.transcript_boundary_after_item(other.id, stable) is None
    assert conversation_store.transcript_boundary_after_item(conv.id, "ef" * 16) is None
    with conversation_store._conv_session("test_setup") as session:
        row = session.get(
            SqlConversationItem,
            (
                current_workspace_id(),
                conv.id,
                stable,
                persisted.created_at,
            ),
        )
        assert row is not None
        values = {column.key: getattr(row, column.key) for column in row.__table__.columns}
        values["created_at"] += 1
        session.add(SqlConversationItem(**values))
    if reject_ambiguous:
        assert conversation_store.get_item(conv.id, stable, reject_ambiguous=True) is None
    else:
        with pytest.raises(MultipleResultsFound):
            conversation_store.get_item(conv.id, stable)


def test_append_without_stable_id_still_duplicates(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """No stable id keeps the legacy contract: every append inserts."""
    conv = conversation_store.create_conversation()
    item = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
    )
    [a] = conversation_store.append(conv.id, [item])
    [b] = conversation_store.append(conv.id, [item])
    assert a.id != b.id
    assert b.deduplicated is False


def test_append_dedupe_does_not_burn_a_position(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A dedupe hit allocates no position: later items stay contiguous."""
    conv = conversation_store.create_conversation()
    stable = "cd" * 16
    dup = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "one"}]),
        stable_id=stable,
    )
    conversation_store.append(conv.id, [dup])
    # duplicate + a genuinely new item in one batch
    fresh = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": "two"}],
            agent="worker",
        ),
    )
    [got_dup, got_fresh] = conversation_store.append(conv.id, [dup, fresh])
    assert got_dup.deduplicated is True
    assert got_fresh.deduplicated is False
    page = conversation_store.list_items(conv.id)
    assert len(page.data) == 2


def test_pure_dedupe_append_leaves_conversation_metadata_alone(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A duplicate-only re-post must not make the conversation look active."""
    conv = conversation_store.create_conversation()
    item = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
        stable_id="ef" * 16,
    )
    conversation_store.append(conv.id, [item])
    before = conversation_store.get_conversation(conv.id)
    assert before is not None

    conversation_store.append(conv.id, [item])
    after = conversation_store.get_conversation(conv.id)
    assert after is not None
    assert after.updated_at == before.updated_at


def test_same_stable_id_twice_in_one_batch_inserts_once(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """In-batch twins collapse instead of colliding on the primary key."""
    conv = conversation_store.create_conversation()
    item = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
        stable_id="0a" * 16,
    )
    [a, b] = conversation_store.append(conv.id, [item, item])
    assert a.id == b.id
    assert a.deduplicated is False
    assert b.deduplicated is True
    assert len(conversation_store.list_items(conv.id).data) == 1

    # Differing duplicate statuses can make admission disagree with the inserted row.
    features = resolve_feature_flags({"OMNIGENT_FEATURES": "saved_message_delivery"})
    conversation_store.saved_message_delivery_enabled = lambda: features.enabled(
        Feature.SAVED_MESSAGE_DELIVERY
    )
    waiting = item.model_copy(
        update={"response_id": PENDING_INPUT_RESPONSE_ID, "status": "in_progress"}
    )
    conversation_store.append(
        conv.id,
        [
            waiting.model_copy(update={"stable_id": uuid.uuid4().hex})
            for _ in range(MAX_PENDING_INPUTS)
        ],
    )
    twin = waiting.model_copy(update={"stable_id": uuid.uuid4().hex})
    with pytest.raises(OmnigentError, match="Undelivered messages are piling up"):
        conversation_store.append(conv.id, [twin, twin.model_copy(update={"status": "failed"})])
    assert len(conversation_store.list_pending_inputs(conv.id)) == MAX_PENDING_INPUTS
    assert conversation_store.get_item(conv.id, twin.stable_id) is None
    assert conversation_store.settle_pending_inputs(conv.id, cancel=True) == []


def test_repeated_persisted_twin_batch_leaves_conversation_metadata_alone(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry batch repeating one already-persisted stable id is a pure duplicate.

    Concurrent forwarders can deliver the same record twice in one batch
    after it already persisted: every item resolves to the stored row, so
    nothing inserts and the conversation must not look active.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 1000)
    conv = conversation_store.create_conversation()
    item = NewConversationItem(
        type="message",
        response_id="resp_x",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
        stable_id="1b" * 16,
    )
    conversation_store.append(conv.id, [item])

    monkeypatch.setattr(store_mod, "now_epoch", lambda: 2000)
    [a, b] = conversation_store.append(conv.id, [item, item])
    assert a.deduplicated is True
    assert b.deduplicated is True
    assert a.id == b.id
    after = conversation_store.get_conversation(conv.id)
    assert after is not None
    assert after.updated_at == 1000
    assert len(conversation_store.list_items(conv.id).data) == 1


def test_append_probes_stable_ids_in_bounded_batches(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The idempotency probe binds at most one batch of stable ids per statement.

    An import can carry more stable ids than one statement may bind, and a
    re-post spanning several batches must still dedupe every persisted id.
    """
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "_APPEND_STABLE_ID_PROBE_BATCH", 2)
    conv = conversation_store.create_conversation()

    def item(n: int) -> NewConversationItem:
        return NewConversationItem(
            type="message",
            response_id="resp_x",
            data=MessageData(role="user", content=[{"type": "input_text", "text": f"m{n}"}]),
            stable_id=f"{n:02x}" * 16,
        )

    conversation_store.append(conv.id, [item(n) for n in range(5)])
    probe_params: list[int] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM conversation_items" in statement and " IN (" in statement:
            probe_params.append(len(parameters))

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        appended = conversation_store.append(conv.id, [item(n) for n in range(7)])
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)

    assert [i.deduplicated for i in appended] == [True] * 5 + [False] * 2
    # Each probe binds the workspace and conversation ids plus at most two stable ids.
    assert sorted(probe_params) == [3, 4, 4, 4]
    assert len(conversation_store.list_items(conv.id).data) == 7


# ── Connection-checkout budget ─────────────────────────


def _count_checkouts(*engines: Any) -> tuple[list[int], Callable[[], None]]:
    """Count pool checkouts across ``engines`` (deduplicated).

    Attach *after* any setup writes so only the read under test is counted.

    :returns: ``(count, detach)`` — a one-element list incremented per
        checkout, plus a zero-arg callable that removes the listeners.
    """
    count = [0]

    def _on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        count[0] += 1

    unique = list(dict.fromkeys(engines))
    for engine in unique:
        event.listen(engine, "checkout", _on_checkout)

    def _detach() -> None:
        for engine in unique:
            event.remove(engine, "checkout", _on_checkout)

    return count, _detach


def test_get_conversation_costs_one_checkout(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """One logical read = one pool checkout, and it still returns every field.

    ``get_conversation`` reads the AP ``conversations`` row plus the Omnigent
    ``omnigent_conversation_metadata`` row. In single-DB mode both live on one
    engine, so the whole read must share a single checkout — every extra
    checkout is a ``pool_pre_ping`` round trip on Lakebase, on the hottest read
    in the product. Counting checkouts (not milliseconds) keeps this immune to
    load noise.
    """
    created = conversation_store.create_conversation(
        title="budget",
        runner_id="runner_budget",
        host_id="4f64b6ee625f4e8259185c35c6e63f3d",
        workspace="/tmp/ws",
        git_branch="feature/x",
    )
    conversation_store.set_labels(created.id, {"tag": "value"})

    count, detach = _count_checkouts(conversation_store._conv_engine, conversation_store._engine)
    try:
        conv = conversation_store.get_conversation(created.id)
    finally:
        detach()

    assert count[0] == 1, f"get_conversation must take one checkout, got {count[0]}"
    assert conv is not None
    # AP-table fields.
    assert conv.title == "budget"
    # Omnigent-metadata fields — all None if the metadata read were dropped.
    assert (conv.runner_id, conv.host_id) == (
        "runner_budget",
        "4f64b6ee625f4e8259185c35c6e63f3d",
    )
    assert (conv.workspace, conv.git_branch) == ("/tmp/ws", "feature/x")
    assert conv.labels == {"tag": "value"}


def test_get_conversation_keeps_distinct_query_names(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Sharing one checkout must not collapse the three reads' semantic names."""
    from omnigent.db import current_query_name

    created = conversation_store.create_conversation(title="named")
    conversation_store.set_labels(created.id, {"tag": "value"})

    names: list[str | None] = []

    def _capture(
        _conn: object,
        _cursor: object,
        statement: str,
        _params: object,
        _ctx: object,
        _many: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            names.append(current_query_name())

    engine = conversation_store._conv_engine
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        assert conversation_store.get_conversation(created.id) is not None
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert names == [
        "omnigent.conversation_store.select_conversation_by_id",
        "omnigent.conversation_store.select_conversation_metadata_by_id",
        "omnigent.conversation_store.select_conversation_labels",
    ], names


def _seed_session_read_variants(store: SqlAlchemyConversationStore) -> list[str]:
    """Seed a fully populated session, its sub-agent and a session without metadata."""
    from sqlalchemy import delete, insert, update

    from omnigent.db.db_models import (
        SqlConversationLabel,
        SqlConversationMetadata,
        current_workspace_id,
    )
    from omnigent.session_recovery import RECOVERY_LABEL_PREFIX

    parent = store.create_conversation(
        title="populated",
        agent_id="0a" * 16,
        runner_id="runner_populated",
        workspace="/tmp/ws",
        git_branch="feature/read",
        terminal_launch_args=["--flag", "value"],
        inference_snapshot={"model": "example-model", "provider": "example"},
        labels={"tag": "value", "other": "kept"},
        reasoning_effort="high",
        model_override="example-model",
    )
    store.set_session_state(parent.id, {"phase": "running"})
    store.set_session_usage(parent.id, {"total_cost_usd": 1.25})
    store.set_session_live_status(parent.id, "waiting")
    store.set_pending_elicitation_count(parent.id, 2)
    store.set_background_work_running(parent.id, True)
    store.set_task_summary(parent.id, "summarize the read")
    child = store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, sub_agent_name="helper"
    )
    orphan = store.create_conversation(title="no metadata", labels={"tag": "orphan"})
    with store._session("seed_session_read_variants") as session:
        session.execute(
            delete(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == orphan.id,
            )
        )
        # Whole-row reads must keep skipping the stored pull-request list.
        session.execute(
            update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == parent.id,
            )
            .values(pull_requests="[]")
        )
    with store._conv_session("seed_session_read_variants") as session:
        session.execute(
            insert(SqlConversationLabel).values(
                workspace_id=current_workspace_id(),
                conversation_id=parent.id,
                key=RECOVERY_LABEL_PREFIX + "phase",
                value='"stopped"',
                updated_at=1,
            )
        )
    return [parent.id, child.id, orphan.id]


def _orm_loaded_conversation(
    store: SqlAlchemyConversationStore,
    conversation_id: str,
    label_keys: tuple[str, ...] | None,
) -> Conversation | None:
    """Build the entity from ORM loads of its rows, as an independent reference."""
    from sqlalchemy import select

    from omnigent.db.db_models import (
        SqlConversation,
        SqlConversationLabel,
        SqlConversationMetadata,
        current_workspace_id,
    )
    from omnigent.session_recovery import RECOVERY_LABEL_PREFIX
    from omnigent.stores.conversation_store.sqlalchemy_store import _to_conversation

    key = (current_workspace_id(), conversation_id)
    with Session(store._conv_engine) as ap_session, Session(store._engine) as meta_session:
        row = ap_session.get(SqlConversation, key)
        if row is None:
            return None
        labels = {
            label.key: label.value
            for label in ap_session.scalars(
                select(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == key[0],
                    SqlConversationLabel.conversation_id == conversation_id,
                )
            )
            if label_keys != ()
            and (label_keys is None or label.key in label_keys)
            and not label.key.startswith(RECOVERY_LABEL_PREFIX)
        }
        return _to_conversation(row, meta_session.get(SqlConversationMetadata, key), labels)


@pytest.mark.parametrize("label_keys", [None, (), ("tag",), ("tag", "absent")])
@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
def test_session_reads_return_what_orm_row_loads_return(
    request: pytest.FixtureRequest,
    store_fixture: str,
    label_keys: tuple[str, ...] | None,
) -> None:
    """Single and bulk session reads build the same entities as ORM loads of the rows.

    Covers every field kind (JSON blobs, booleans, counts, overrides), a sub-agent, a
    session without metadata, label-key selection, filtered recovery labels, missing and
    duplicate ids, workspace isolation, and single- and split-database stores.
    """
    from omnigent.db.db_models import workspace_scope

    store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)
    ids = _seed_session_read_variants(store)
    missing = uuid.uuid4().hex
    expected = {cid: _orm_loaded_conversation(store, cid, label_keys) for cid in ids}
    assert all(conv is not None for conv in expected.values()), expected
    assert expected[ids[0]].labels == (  # type: ignore[union-attr]
        {}
        if label_keys == ()
        else {"tag": "value"}
        if label_keys
        else {"tag": "value", "other": "kept"}
    )
    assert expected[ids[2]].runner_id is None  # type: ignore[union-attr]

    for cid in ids:
        assert store.get_conversation(cid, label_keys=label_keys) == expected[cid]
    assert store.get_conversation(missing, label_keys=label_keys) is None
    with recorded_statements(engines=[store._conv_engine, store._engine]) as statements:
        assert store.get_conversations([*ids, ids[0], missing], label_keys=label_keys) == expected
    if label_keys == ():
        assert not any("conversation_labels" in sql for sql in statements), statements

    with workspace_scope(101):
        assert store.get_conversation(ids[0], label_keys=label_keys) is None
        assert store.get_conversations(ids, label_keys=label_keys) == {}


@pytest.mark.parametrize("page_limit", [1, 2, 10])
@pytest.mark.parametrize("store_fixture", ["conversation_store", "split_db_conversation_store"])
def test_session_list_pages_preserve_entities_without_orm_hydration(
    request: pytest.FixtureRequest, store_fixture: str, page_limit: int
) -> None:
    from omnigent.db.db_models import SqlConversation, SqlConversationMetadata, workspace_scope

    store: SqlAlchemyConversationStore = request.getfixturevalue(store_fixture)
    ids = _seed_session_read_variants(store)
    store.update_conversation(ids[1], archived=True)
    expected = [_orm_loaded_conversation(store, cid, None) for cid in sorted(ids)]
    with workspace_scope(101):
        other = store.create_conversation(
            conversation_id=ids[0],
            title="other workspace",
            runner_id="other-runner",
            labels={"tag": "other"},
        )

    loaded: list[str] = []

    def record_load(_session: Session, instance: object) -> None:
        if isinstance(instance, SqlConversation | SqlConversationMetadata):
            loaded.append(type(instance).__name__)

    engines = list(dict.fromkeys([store._conv_engine, store._engine]))
    event.listen(Session, "loaded_as_persistent", record_load)
    try:
        after = None
        for offset in range(0, len(expected), page_limit):
            with recorded_statements(engines=engines) as statements:
                page = store.list_conversations(
                    limit=page_limit,
                    after=after,
                    kind=None,
                    include_archived=True,
                    sort_by="id",
                    order="asc",
                )
            assert page.data == expected[offset : offset + page_limit]
            assert page.first_id == page.data[0].id
            assert page.last_id == page.data[-1].id
            assert page.has_more == (offset + page_limit < len(expected))
            reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
            # Conversation, labels and metadata; a continuation adds one cursor lookup.
            assert len(reads) == 3 + (after is not None), reads
            assert not any("pull_requests" in sql for sql in reads), reads
            after = page.last_id

        with workspace_scope(101):
            assert store.list_conversations(kind=None).data == [other]
        with workspace_scope(102):
            with recorded_statements(engines=engines) as statements:
                empty = store.list_conversations(kind=None)
            assert empty.data == []
            assert empty.first_id is None and empty.last_id is None and not empty.has_more
            assert (
                len([sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]) == 1
            )
    finally:
        event.remove(Session, "loaded_as_persistent", record_load)

    assert loaded == []


@pytest.mark.parametrize(
    ("read", "statements", "checkouts"),
    [
        ("get_conversation", 3, 1),
        ("get_conversation_without_labels", 2, 1),
        ("get_conversation_missing", 1, 1),
        ("get_conversations", 3, 2),
        ("get_conversations_without_labels", 2, 2),
        ("get_conversations_missing", 1, 1),
        ("get_conversations_empty", 0, 0),
    ],
)
def test_session_reads_statement_and_checkout_counts(
    conversation_store: SqlAlchemyConversationStore,
    read: str,
    statements: int,
    checkouts: int,
) -> None:
    """Pin each session read's statements and pool checkouts on a single database.

    SQLite adds its two per-checkout PRAGMAs on top (5 and 7 statements for one and
    two checkouts). No read selects the deferred pull-request list.
    """
    store = conversation_store
    first, _child, second = _seed_session_read_variants(store)
    missing = uuid.uuid4().hex
    calls: dict[str, Callable[[], object]] = {
        "get_conversation": lambda: store.get_conversation(first),
        "get_conversation_without_labels": lambda: store.get_conversation(first, label_keys=()),
        "get_conversation_missing": lambda: store.get_conversation(missing),
        "get_conversations": lambda: store.get_conversations([first, second]),
        "get_conversations_without_labels": lambda: store.get_conversations(
            [first, second], label_keys=()
        ),
        "get_conversations_missing": lambda: store.get_conversations([missing]),
        "get_conversations_empty": lambda: store.get_conversations([]),
    }
    engines = list(dict.fromkeys([store._conv_engine, store._engine]))
    count, detach = _count_checkouts(*engines)
    try:
        with recorded_statements(engines=engines) as recorded:
            calls[read]()
    finally:
        detach()

    reads = [sql for sql in recorded if not sql.lstrip().upper().startswith("PRAGMA")]
    assert len(reads) == statements, reads
    assert count[0] == checkouts
    assert not any("pull_requests" in sql for sql in reads), reads


@pytest.mark.parametrize("operation", ["clear", "replace"])
@pytest.mark.parametrize("changed", [None, "runner", "host"])
def test_runner_write_checks_expected_binding(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    operation: str,
    changed: str | None,
) -> None:
    store = conversation_store
    before = store.create_conversation(runner_id="original-runner", workspace="/original")
    if changed == "runner":
        store.replace_runner_id(before.id, "newer-runner")
    elif changed == "host":
        _register_host(db_uri, "a" * 32)
        store.set_host_id(before.id, "a" * 32)
    current = store.get_conversation(before.id)

    def write():
        if operation == "clear":
            return store.clear_runner_id(before.id, expected_binding=before)
        return store.replace_runner_id(before.id, "replacement-runner", expected_binding=before)

    if changed is not None:
        with pytest.raises(ValueError, match="binding changed"):
            write()
        assert store.get_conversation(before.id) == current
    else:
        saved = write()
        assert saved.runner_id == (None if operation == "clear" else "replacement-runner")
        assert saved.host_id == before.host_id
        assert saved.updated_at == before.updated_at


@pytest.mark.parametrize(
    ("binding_state", "guarded"),
    [
        ("missing", False),
        ("matching", False),
        ("profile_conflict", False),
        ("host_conflict", False),
        # A Factory launch on split stores accepts the profile in the guard's transaction.
        ("missing", True),
        # The launch read the archived session in one project; it then moved to another,
        # whose cleanup certified it.
        ("project_conflict", True),
    ],
)
def test_reassign_runner_accepts_profile_and_host_atomically(
    db_uri: str, tmp_path: Path, binding_state: str, guarded: bool
) -> None:
    from omnigent.stores.sandbox_profile_store import SandboxProfileStore

    store = SqlAlchemyConversationStore(
        db_uri, f"sqlite:///{tmp_path / 'history.db'}" if guarded else None
    )
    factory = _enable_factory_binding(store, "c" * 32, "e" * 32) if guarded else None
    profiles = SandboxProfileStore(store)
    host_id = "a" * 32
    _register_host(db_uri, host_id)
    store.create_conversation(runner_id="profile-runner", host_id=host_id, workspace="/trusted")
    target = store.create_conversation(project_id="c" * 32 if guarded else None)
    snapshot = {**_ACCEPTED_PROFILE, "revision": "accepted"}
    if binding_state not in ("missing", "project_conflict"):
        profiles.bind_session(
            target.id,
            {**snapshot, "revision": "other"} if binding_state == "profile_conflict" else snapshot,
        )
    if binding_state == "host_conflict":
        _register_host(db_uri, "b" * 32)
        store.set_host_id(target.id, "b" * 32, "/other")
        target = store.get_conversation(target.id)
    stale_launch = None
    if binding_state == "project_conflict":
        from omnigent.stores.conversation_store import (
            PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
            project_cleanup_certificate,
        )

        store.update_conversation(target.id, archived=True)
        stale_launch = store.get_conversation(target.id)
        assert store.set_conversation_project(target.id, "e" * 32, fence_project=True)
        store.set_labels(
            target.id,
            {PROJECT_CLEANUP_COMPLETED_LABEL_KEY: project_cleanup_certificate("e" * 32, "f")},
        )
    target = store.get_conversation(target.id)
    assert target is not None
    before_profile = profiles.get_session_snapshot(target.id)
    before_host = profiles.get_session_host_id(target.id)

    def rotate():
        store.reassign_runner_with_host(
            target.id,
            host_id,
            "profile-runner",
            expected_runner_id=None,
            profile_snapshot=snapshot,
            launch_binding=(stale_launch or target) if guarded else None,
        )

    if binding_state.endswith("conflict"):
        with pytest.raises(ValueError, match=r"cannot be|binding changed"):
            rotate()
        assert store.get_conversation(target.id) == target
        assert profiles.get_session_snapshot(target.id) == before_profile
        assert profiles.get_session_host_id(target.id) == before_host
    else:
        if guarded:
            from omnigent.db import current_query_name

            def fail_history_commit(_connection) -> None:
                if (current_query_name() or "").endswith("claim_factory_runner"):
                    raise RuntimeError("history commit failed")

            # The profile labels commit before metadata, so their failure binds no runner.
            event.listen(store._conv_engine, "commit", fail_history_commit)
            try:
                with pytest.raises(RuntimeError, match="history commit failed"):
                    rotate()
            finally:
                event.remove(store._conv_engine, "commit", fail_history_commit)
            assert store.get_conversation(target.id) == target
            assert profiles.get_session_snapshot(target.id) == before_profile
        rotate()
        saved = store.get_conversation(target.id)
        assert saved is not None and saved.runner_id == "profile-runner"
        assert saved.host_id == host_id and saved.workspace == "/trusted"
        assert profiles.get_session_snapshot(target.id) == snapshot
        assert profiles.get_session_host_id(target.id) == host_id
    if factory is not None:
        factory.close()


def test_clear_host_binding_requires_the_expected_host(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    old_host_id, current_host_id = uuid.uuid4(), uuid.uuid4()
    session = conversation_store.create_conversation()
    conversation_store.set_host_id(session.id, old_host_id.hex, "/old")
    conversation_store.set_host_id(
        session.id, current_host_id.hex, "/current", git_branch="current-branch"
    )
    conversation_store.replace_runner_id(session.id, "current-runner")
    current = conversation_store.get_conversation(session.id)
    assert current is not None

    unchanged = conversation_store.clear_host_binding(session.id, expected_host_id=old_host_id.hex)
    assert unchanged == current
    assert conversation_store.get_conversation(session.id) == current

    cleared = conversation_store.clear_host_binding(
        session.id, expected_host_id=str(current_host_id)
    )
    assert cleared.host_id is None and cleared.workspace is None
    assert cleared.git_branch is None and cleared.runner_id is None
    assert cleared.updated_at == current.updated_at
    assert conversation_store.get_conversation(session.id) == cleared


_ACCEPTED_PROFILE = {
    "id": "build",
    "provider": "company",
    "revision": "v1",
    "user_id": "alice@example.test",
    "workspace_id": 0,
    "name": "Build",
    "description": "Accepted description",
}


@pytest.mark.parametrize("changed_field", list(_ACCEPTED_PROFILE))
def test_profiled_host_binding_preserves_accepted_snapshot(conversation_store, changed_field):
    from omnigent.stores.sandbox_profile_store import SandboxProfileStore

    profiles = SandboxProfileStore(conversation_store)
    conversation = conversation_store.create_conversation()
    profiles.bind_session(conversation.id, _ACCEPTED_PROFILE)
    before = conversation_store.get_profile_host_binding(conversation.id)
    host_snapshot = {
        **_ACCEPTED_PROFILE,
        changed_field: 42 if changed_field == "workspace_id" else "changed",
    }
    host_id = uuid.uuid4().hex

    def bind():
        conversation_store.bind_profiled_host(
            conversation.id, host_id, "/workspace", host_snapshot, expected_binding=before
        )

    if changed_field in ("name", "description"):
        bind()
        bound = conversation_store.get_profile_host_binding(conversation.id)
        assert bound.host_id == bound.profile_host_id == host_id
        assert bound.profile_snapshot == before.profile_snapshot
    else:
        with pytest.raises(ValueError, match=r"cannot be changed|another workspace"):
            bind()
        assert conversation_store.get_profile_host_binding(conversation.id) == before


@pytest.mark.parametrize("pending_cleanup", [False, True])
def test_profiled_host_binding_recovers_after_shared_host_deletion(
    conversation_store, db_uri, pending_cleanup
):
    from omnigent.db.utils import now_epoch
    from omnigent.stores.sandbox_profile_store import SandboxProfileStore

    hosts = HostStore(db_uri)
    profiles = SandboxProfileStore(conversation_store)
    old_host_id, new_host_id = uuid.uuid4().hex, uuid.uuid4().hex
    hosts.register_managed_host(
        host_id=old_host_id,
        name="shared-host",
        user_id="alice@example.test",
        token="launch-token",
        provider="company",
        sandbox_id="old-sandbox" if pending_cleanup else None,
        token_expires_at=now_epoch() + 3600,
    )
    _register_host(db_uri, new_host_id)
    conversations = [conversation_store.create_conversation() for _ in range(2)]
    for conversation in conversations:
        conversation_store.bind_profiled_host(
            conversation.id, old_host_id, "/old", _ACCEPTED_PROFILE
        )
        # A detached conversation still cannot leave a host that remains available.
        conversation_store.clear_host_binding(conversation.id)
        with pytest.raises(ValueError, match="binding changed"):
            conversation_store.bind_profiled_host(
                conversation.id, new_host_id, "/new", _ACCEPTED_PROFILE
            )
        conversation_store.set_host_id(conversation.id, old_host_id, "/old")

    hosts.delete_host(old_host_id)
    assert hosts.get_host(old_host_id) is None
    for conversation in conversations:
        previous = conversation_store.get_profile_host_binding(conversation.id)
        assert previous.host_id is None
        conversation_store.bind_profiled_host(
            conversation.id, new_host_id, "/new", _ACCEPTED_PROFILE
        )
        bound = conversation_store.get_profile_host_binding(conversation.id)
        assert bound.host_id == bound.profile_host_id == new_host_id
        assert bound.profile_snapshot == previous.profile_snapshot
        assert profiles.get_session_snapshot(conversation.id) == _ACCEPTED_PROFILE


@pytest.mark.parametrize("failure", ["metadata_update", "guarded_split_history_commit"])
def test_profiled_host_binding_commits_atomically(db_uri, tmp_path, failure):
    from sqlalchemy import event

    from omnigent.db import current_query_name
    from omnigent.stores.sandbox_profile_store import SandboxProfileStore

    # A guarded bind on split stores commits history first, so its failure binds nothing.
    guarded = failure == "guarded_split_history_commit"
    conversation_store = SqlAlchemyConversationStore(
        db_uri, f"sqlite:///{tmp_path / 'history.db'}" if guarded else None
    )
    factory = _enable_factory_binding(conversation_store, "c" * 32) if guarded else None
    profiles = SandboxProfileStore(conversation_store)
    conversation = conversation_store.create_conversation(project_id="c" * 32 if guarded else None)
    snapshot = _ACCEPTED_PROFILE
    profiles.bind_session(conversation.id, snapshot)
    conversation = conversation_store.get_conversation(conversation.id)
    assert conversation is not None
    runner_id = "d" * 32 if guarded else None
    host_id = uuid.uuid4().hex
    writes = []

    def interrupt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE ") and "omnigent_conversation_metadata" in statement:
            writes.append(statement)
            raise RuntimeError("interrupted binding transaction")

    def fail_history_commit(_connection) -> None:
        if (current_query_name() or "").endswith("accept_sandbox_profile"):
            writes.append("COMMIT")
            raise RuntimeError("interrupted binding transaction")

    engine, name, listener = (
        (conversation_store._conv_engine, "commit", fail_history_commit)
        if guarded
        else (conversation_store._engine, "after_cursor_execute", interrupt)
    )
    event.listen(engine, name, listener)
    try:
        with pytest.raises(RuntimeError, match="interrupted binding"):
            conversation_store.bind_profiled_host(
                conversation.id,
                host_id,
                "/workspace",
                snapshot,
                runner_id=runner_id,
                launch_binding=conversation if guarded else None,
            )
    finally:
        event.remove(engine, name, listener)
    assert writes
    assert conversation_store.get_conversation(conversation.id) == conversation
    assert profiles.get_session_snapshot(conversation.id) == snapshot
    assert profiles.get_session_host_id(conversation.id) is None
    conversation_store.bind_profiled_host(
        conversation.id,
        host_id,
        "/workspace",
        snapshot,
        runner_id=runner_id,
        launch_binding=conversation if guarded else None,
    )
    bound = conversation_store.get_conversation(conversation.id)
    assert bound is not None and bound.runner_id == runner_id
    assert bound.host_id == profiles.get_session_host_id(conversation.id) == host_id
    if factory is not None:
        factory.close()


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("binding_state", ["unchanged", "newer_runner", "deleted_host"])
def test_profiled_host_rollback_preserves_prior_and_newer_bindings(
    conversation_store, db_uri, accepted, binding_state
):
    from omnigent.stores.sandbox_profile_store import SandboxProfileStore

    profiles = SandboxProfileStore(conversation_store)
    conversation = conversation_store.create_conversation()
    snapshot = _ACCEPTED_PROFILE
    host_id = uuid.uuid4().hex
    if binding_state == "deleted_host":
        hosts = HostStore(db_uri)
        hosts.register_managed_host(
            host_id=host_id,
            name="profiled-host",
            user_id=RESERVED_USER_LOCAL,
            token="launch-token",
            provider="modal",
            sandbox_id="sandbox",
            token_expires_at=2_000_000_000,
        )
        conversation_store.set_host_id(conversation.id, host_id, "/previous")
    if accepted:
        profiles.bind_session(conversation.id, snapshot)
    conversation = conversation_store.get_conversation(conversation.id)
    previous = conversation_store.bind_profiled_host(
        conversation.id,
        host_id,
        "/workspace",
        snapshot,
        runner_id="attempt",
        git_branch="launch",
    )
    if binding_state == "newer_runner":
        conversation_store.replace_runner_id(conversation.id, "replacement")
    elif binding_state == "deleted_host":
        hosts.delete_host(host_id)
    before_rollback = conversation_store.get_conversation(conversation.id)
    assert conversation_store.rollback_profiled_host(
        previous, expected_host_id=host_id, expected_runner_id="attempt"
    ) is (binding_state == "unchanged")
    current = conversation_store.get_conversation(conversation.id)
    if binding_state == "deleted_host":
        assert current == before_rollback and current.host_id is None
        assert profiles.get_session_snapshot(conversation.id) == snapshot
    elif binding_state == "newer_runner":
        assert current.runner_id == "replacement" and current.host_id == host_id
        assert current.workspace == "/workspace" and current.git_branch == "launch"
        assert profiles.get_session_host_id(conversation.id) == host_id
        assert profiles.get_session_snapshot(conversation.id) == snapshot
    else:
        assert current == conversation
        assert profiles.get_session_snapshot(conversation.id) == (snapshot if accepted else None)
        assert profiles.get_session_host_id(conversation.id) is None


@pytest.mark.parametrize("sandbox_id", [None, "sandbox"])
def test_host_transfer_rollback_keeps_session_rebindable_after_source_deletion(
    conversation_store, db_uri, sandbox_id
):
    hosts = HostStore(db_uri)
    previous_host_id, target_host_id = uuid.uuid4().hex, uuid.uuid4().hex
    hosts.register_managed_host(
        host_id=previous_host_id,
        name="previous-host",
        user_id=RESERVED_USER_LOCAL,
        token="launch-token",
        provider="modal",
        sandbox_id=sandbox_id,
        token_expires_at=2_000_000_000,
    )
    hosts.upsert_on_connect(target_host_id, "target-host", RESERVED_USER_LOCAL)
    conversation = conversation_store.create_conversation(
        host_id=previous_host_id, workspace="/previous"
    )
    previous = conversation_store.get_profile_host_binding(conversation.id)
    assert conversation_store.set_runner_id(conversation.id, "attempt")
    conversation_store.set_host_id(conversation.id, target_host_id, "/workspace", "launch")
    hosts.delete_host(previous_host_id)

    assert conversation_store.rollback_profiled_host(
        previous, expected_host_id=target_host_id, expected_runner_id="attempt"
    )
    current = conversation_store.get_conversation(conversation.id)
    assert current.runner_id is None and current.host_id is None
    assert current.workspace is None and current.git_branch is None
    assert conversation_store.set_runner_id(conversation.id, "retry")
    conversation_store.set_host_id(conversation.id, target_host_id, "/workspace")


@pytest.mark.parametrize("change", ["profile", "workspace"])
def test_profiled_host_binding_rejects_stale_rollback_state(conversation_store, db_uri, change):
    from omnigent.stores.sandbox_profile_store import SandboxProfileStore

    profiles = SandboxProfileStore(conversation_store)
    conversation = conversation_store.create_conversation()
    snapshot = _ACCEPTED_PROFILE
    host_id = uuid.uuid4().hex
    previous = conversation_store.get_profile_host_binding(conversation.id)
    if change == "profile":
        profiles.bind_session(conversation.id, snapshot)
    else:
        conversation_store.set_host_id(conversation.id, host_id, "/new-workspace")
    current = conversation_store.get_profile_host_binding(conversation.id)
    with pytest.raises(ValueError, match="binding changed"):
        conversation_store.bind_profiled_host(
            conversation.id,
            host_id,
            "/attempt",
            snapshot,
            runner_id="attempt",
            expected_binding=previous,
        )
    assert conversation_store.get_profile_host_binding(conversation.id) == current


def test_list_conversations_sort_by_id_pages_a_spawn_tree_in_id_order(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``sort_by="id"`` orders one spawn tree by id, the order of the
    ``(workspace_id, root_conversation_id, id)`` index, so a capped read of
    the tree examines at most the cap; cursors page through it."""
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id
    )
    grandchildren = [
        conversation_store.create_conversation(kind="sub_agent", parent_conversation_id=child.id)
        for _ in range(3)
    ]
    other = conversation_store.create_conversation()
    conversation_store.create_conversation(kind="sub_agent", parent_conversation_id=other.id)
    expected = sorted([child.id, *(g.id for g in grandchildren)])

    first = conversation_store.list_conversations(
        limit=2, kind="sub_agent", root_conversation_id=root.id, order="asc", sort_by="id"
    )
    rest = conversation_store.list_conversations(
        limit=10,
        after=first.last_id,
        kind="sub_agent",
        root_conversation_id=root.id,
        order="asc",
        sort_by="id",
    )

    assert [c.id for c in first.data] == expected[:2]
    assert first.has_more is True
    assert [c.id for c in rest.data] == expected[2:]
    assert rest.has_more is False


def test_spawn_tree_read_examines_rows_through_the_root_index(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``list_spawn_tree`` (no kind or archived filter, ``sort_by="id"``)
    is served in index order with no sort step, so ``limit`` bounds the rows
    examined even when the tree holds many archived sub-agents."""
    from sqlalchemy import event

    if conversation_store._conv_engine.dialect.name != "sqlite":
        pytest.skip("SQLite EXPLAIN QUERY PLAN only; other dialects keep the behavioural coverage")
    root = conversation_store.create_conversation()
    for i in range(30):
        child = conversation_store.create_conversation(
            kind="sub_agent", parent_conversation_id=root.id
        )
        if i % 2:
            conversation_store.update_conversation(child.id, archived=True)
    engine = conversation_store._conv_engine
    statements: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        if "root_conversation_id" in statement and "ORDER BY" in statement:
            statements.append((statement, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        page = conversation_store.list_spawn_tree(root.id, limit=5)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert len(page.data) == 5 and page.has_more
    # Every read the tree load issues (rows, then SQLite insertion-order
    # tiebreakers) walks the root index with no sort step.
    assert len(statements) == 2
    with engine.connect() as conn:
        for statement, params in statements:
            plan = " ".join(
                str(row[-1])
                for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
            )
            assert "ix_conversations_root_conversation_id" in plan, plan
            assert "TEMP B-TREE" not in plan, plan


def test_spawn_tree_usage_maps_public_ids(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """Guard mapped trees and usage together, which identity-only store tests cannot expose."""

    class PublicIdStore(SqlAlchemyConversationStore):
        def _conversation_storage_id(self, conversation_id: str) -> str:
            return conversation_id.removeprefix("public-")

        def _public_conversation_id(self, stored: str) -> str:
            return f"public-{stored}"

    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id
    )
    grandchild = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=child.id
    )
    for index, conversation in enumerate((root, child, grandchild), start=1):
        conversation_store.set_session_usage(conversation.id, {"total_cost_usd": index * 0.5})
    identity = conversation_store.list_spawn_tree_usage(root.id, limit=10)
    store = PublicIdStore(db_uri)

    page = store.list_spawn_tree_usage(f"public-{root.id}", limit=10)

    assert len(page.data) == 3 and not page.has_more
    assert [(row.id, row.parent_conversation_id, row.session_usage) for row in page.data] == [
        (
            f"public-{row.id}",
            f"public-{row.parent_conversation_id}" if row.parent_conversation_id else None,
            row.session_usage,
        )
        for row in identity.data
    ]
    assert page.first_id == f"public-{identity.first_id}"
    assert page.last_id == f"public-{identity.last_id}"


def test_spawn_tree_usage_reads_hierarchy_and_usage_without_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    from sqlalchemy import event

    root = conversation_store.create_conversation(labels={"note": "x" * 100})
    children = [
        conversation_store.create_conversation(
            kind="sub_agent", parent_conversation_id=root.id, labels={"note": "y"}
        )
        for _ in range(3)
    ]
    conversation_store.set_session_usage(children[0].id, {"total_cost_usd": 0.5})
    statements: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        statements.append((statement, params))

    engines = {conversation_store._conv_engine, conversation_store._engine}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", capture)
    try:
        full = conversation_store.list_spawn_tree_usage(root.id, limit=10)
        capped = conversation_store.list_spawn_tree_usage(root.id, limit=2)
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", capture)

    by_id = {row.id: row for row in full.data}
    assert set(by_id) == {root.id, *(child.id for child in children)} and not full.has_more
    assert by_id[root.id].parent_conversation_id is None
    assert by_id[children[0].id].parent_conversation_id == root.id
    assert by_id[children[0].id].session_usage == {"total_cost_usd": 0.5}
    assert by_id[children[1].id].session_usage == {}
    assert len(capped.data) == 2 and capped.has_more
    # Labels can grow without bound per conversation, so this read never loads them.
    assert statements and not any("conversation_labels" in s for s, _ in statements)
    if conversation_store._conv_engine.dialect.name == "sqlite":
        # The membership read walks the root index, so its limit bounds the rows examined.
        tree_reads = [(s, p) for s, p in statements if "root_conversation_id" in s]
        with conversation_store._conv_engine.connect() as conn:
            for statement, params in tree_reads:
                plan = " ".join(
                    str(row[-1])
                    for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
                )
                assert "ix_conversations_root_conversation_id" in plan, plan
                assert "TEMP B-TREE" not in plan, plan


@pytest.mark.asyncio
@pytest.mark.parametrize("split_database", [False, True])
@pytest.mark.parametrize("user_id", ["alice", "a" * 112])
async def test_sibling_family_lifecycle(tmp_path, split_database, user_id, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.db.db_models import workspace_scope
    from omnigent.errors import OmnigentError
    from omnigent.stores.conversation_store import (
        FAMILY_PIN_LABEL_PREFIX,
        family_pinned_label_key,
        pinned_label_key,
    )

    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None,
    )
    source = store.create_conversation(conversation_id="1" * 32, title="Coordinator")
    first = store.create_conversation(
        conversation_id="2" * 32,
        title="Research",
        labels={RETIRED_PROJECT_LABEL_KEY: "Other project"},
    )
    second = store.create_conversation(conversation_id="3" * 32, title="Implementation")
    store.set_labels(
        source.id,
        {
            pinned_label_key(user_id): "123",
            RETIRED_PROJECT_LABEL_KEY: "Family project",
            "unrelated": "keep private",
        },
    )
    label_copy_queries = []

    def capture_label_copy(_conn, _cursor, statement, parameters, context, _many):
        columns = getattr(context.compiled.statement, "selected_columns", None)
        if columns is not None and list(columns.keys()) == ["key", "value"]:
            label_copy_queries.append((statement, parameters))

    event.listen(store._conv_engine, "before_cursor_execute", capture_label_copy)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(store.add_new_sibling, source.id, member.id, user_id=user_id)
                for member in (first, second)
            ]
            for future in futures:
                future.result()
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", capture_label_copy)
    assert label_copy_queries
    assert (
        sum(
            ".key IN (" in statement.replace('"', "")
            and set(parameters[-2:])
            == {pinned_label_key(user_id), family_pinned_label_key(user_id)}
            for statement, parameters in label_copy_queries
        )
        >= 2
    )
    family = store.get_session_family(first.id)
    assert [member.id for member in family] == [source.id, first.id, second.id]
    assert all(member.family_id == source.id for member in family)
    # Joining a family clears the retired project label, filed or not.
    assert [member.labels.get(RETIRED_PROJECT_LABEL_KEY) for member in family] == [None] * 3
    assert all("unrelated" not in member.labels for member in family[1:])
    assert {
        row.id for row in store.list_conversations(pinned=True, pinned_owner=user_id).data
    } == {
        source.id,
        first.id,
        second.id,
    }
    assert all("omnigent.session_family_id" not in member.labels for member in family)
    with workspace_scope(424242):
        other_source = store.create_conversation(conversation_id=source.id)
        other_sibling = store.create_conversation(conversation_id="6" * 32)
        store.add_new_sibling(other_source.id, other_sibling.id, user_id=user_id)
        assert {member.id for member in store.get_session_family(other_source.id)} == {
            other_source.id,
            other_sibling.id,
        }
    assert {member.id for member in store.get_session_family(source.id)} == {
        source.id,
        first.id,
        second.id,
    }
    assert all(
        member.parent_conversation_id is None and member.root_conversation_id == member.id
        for member in family
    )
    assert all(family_pinned_label_key(user_id) in member.labels for member in family)
    assert pinned_label_key(user_id) not in family[0].labels
    fork = store.fork_conversation(source.id)
    assert fork.family_id is None
    assert [member.id for member in store.get_session_family(fork.id)] == [fork.id]
    assert not any(key.startswith(FAMILY_PIN_LABEL_PREFIX) for key in fork.labels)
    for parent in (source, fork):
        with pytest.raises(OmnigentError, match="no longer available"):
            store.add_new_sibling(parent.id, first.id, user_id=user_id)
    store.set_labels(first.id, {pinned_label_key(user_id): "234"})
    store.set_family_pin(source.id, "", user_id=user_id)
    assert store.get_conversation(first.id).labels[pinned_label_key(user_id)] == "234"
    project_id = "4" * 32
    with pytest.raises(OmnigentError, match="representative"):
        store.set_conversation_project(first.id, project_id)
    store.set_conversation_project(source.id, project_id)
    assert all(member.project_id == project_id for member in store.get_session_family(second.id))
    store.update_conversation(source.id, archived=True)
    store.set_family_pin(first.id, "345", user_id=user_id)
    assert await store.delete_conversation(source.id)
    assert [member.id for member in store.get_session_family(second.id)] == [first.id, second.id]
    assert store.get_conversation(second.id).labels[family_pinned_label_key(user_id)] == "345"
    later = store.create_conversation(
        conversation_id="5" * 32,
        title="Follow-up",
        labels={RETIRED_PROJECT_LABEL_KEY: "Other project"},
    )
    store.add_new_sibling(second.id, later.id, user_id=user_id)
    assert store.get_conversation(later.id).family_id == source.id
    assert store.get_conversation(later.id).project_id == project_id
    assert RETIRED_PROJECT_LABEL_KEY not in store.get_conversation(later.id).labels
    assert store.get_conversation(later.id).labels[family_pinned_label_key(user_id)] == "345"
    reopened = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None,
    )
    assert {member.id for member in reopened.get_session_family(later.id)} == {
        first.id,
        second.id,
        later.id,
    }

    replacement = store.create_conversation(conversation_id=source.id)
    store.set_conversation_project(replacement.id, None)
    assert store.get_conversation(replacement.id).project_id is None
    assert all(member.project_id == project_id for member in store.get_session_family(later.id))
    candidate = store.create_conversation()
    store.add_new_sibling(replacement.id, candidate.id, user_id=user_id)
    assert (
        store.get_conversation(candidate.id).family_id
        == store.get_conversation(replacement.id).family_id
    )
    assert store.get_conversation(candidate.id).family_id != source.id

    another = store.create_conversation()
    another_sibling = store.create_conversation(
        labels={RETIRED_PROJECT_LABEL_KEY: "Other project"}
    )
    store.add_new_sibling(another.id, another_sibling.id, user_id=user_id)
    assert store.get_conversation(another_sibling.id).project_id is None
    assert RETIRED_PROJECT_LABEL_KEY not in store.get_conversation(another_sibling.id).labels
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store._FAMILY_READ_BATCH_SIZE", 1
    )
    query_sizes = []

    def capture_size(_conn, _cursor, _statement, parameters, _context, _many):
        # Count caller binds once; fixed receipt bounds do not grow with the family.
        bound = _context.compiled_parameters
        query_sizes.append(
            len(bound[0].keys() - {"receipt_prefix", "receipt_prefix_end"})
            if bound
            else len(parameters)
        )

    engines = {store._engine, store._conv_engine}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", capture_size)
    try:
        families = store.get_session_families([source.id, another.id])
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", capture_size)
    assert query_sizes and max(query_sizes) <= 4
    assert [member.id for member in families[source.id]] == [first.id, second.id, later.id]
    assert [member.id for member in families[another.id]] == [another.id, another_sibling.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_failed", [False, True])
async def test_live_family_limit_cleans_up_rejected_creation(
    conversation_store, monkeypatch, cleanup_failed, caplog
):
    from omnigent.errors import OmnigentError
    from omnigent.server.session_families import complete_sibling_creation
    from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS

    store = conversation_store
    source = store.create_conversation()
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
        member = store.create_conversation()
        store.add_new_sibling(source.id, member.id, user_id="alice")
    retained = {member.id for member in store.get_session_family(source.id)}
    assert len(retained) == MAX_SESSION_FAMILY_MEMBERS
    rejected = store.create_conversation()
    if cleanup_failed:

        async def fail_cleanup(session_id):
            assert session_id == rejected.id
            raise RuntimeError("cleanup database unavailable")

        monkeypatch.setattr(store, "delete_conversation", fail_cleanup)
    with pytest.raises(OmnigentError, match="Archive finished sessions"):
        await complete_sibling_creation(store, source.id, rejected.id, user_id="alice")
    if cleanup_failed:
        assert "Failed to discard rejected sibling" in caplog.text
        assert store.get_conversation(rejected.id).family_id is None
    else:
        assert store.get_conversation(rejected.id) is None
    assert {member.id for member in store.get_session_family(source.id)} == retained


def test_sibling_room_check_refuses_only_what_admission_refuses(conversation_store):
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.stores.conversation_store import (
        ARCHIVED_AT_LABEL_KEY,
        MAX_SESSION_FAMILY_MEMBERS,
    )

    store = conversation_store
    source = store.create_conversation()
    store.check_sibling_room(source.id)
    workers = []
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
        store.check_sibling_room(source.id)
        worker = store.create_conversation()
        store.add_new_sibling(source.id, worker.id, user_id="alice")
        workers.append(worker.id)
    with pytest.raises(OmnigentError, match="Archive finished sessions") as full:
        store.check_sibling_room(source.id)
    assert full.value.code == ErrorCode.INVALID_INPUT
    # An archived worker is room: admission detaches it for the newcomer.
    store.update_conversation(workers[0], archived=True)
    store.set_labels(workers[0], {ARCHIVED_AT_LABEL_KEY: "100"})
    store.check_sibling_room(workers[1])
    admitted = store.create_conversation()
    store.add_new_sibling(workers[1], admitted.id, user_id="alice")
    with pytest.raises(OmnigentError, match="Archive finished sessions"):
        store.check_sibling_room(workers[1])
    assert len(store.get_session_family(source.id)) == MAX_SESSION_FAMILY_MEMBERS


@pytest.mark.parametrize("split", [False, True], ids=["one-database", "split-databases"])
def test_sibling_room_check_follows_a_store_that_maps_ids_and_leaves_out_members(
    db_uri, tmp_path, split
):
    # A store whose callers' session ids differ from the stored ones, and whose
    # admission leaves out (and clears) members it finds orphaned, or refuses a caller
    # who doesn't own every member.
    from sqlalchemy import update

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    class MappedFamilyStore(SqlAlchemyConversationStore):
        orphans: set[str] = set()
        non_owner = False

        def _conversation_storage_id(self, conversation_id: str) -> str:
            return conversation_id.removeprefix("ext-")

        def get_conversation(self, conversation_id, *args, **kwargs):
            return super().get_conversation(
                self._conversation_storage_id(conversation_id), *args, **kwargs
            )

        def add_new_sibling(self, source_id, session_id, *, user_id, move_existing=False):
            super().add_new_sibling(
                self._conversation_storage_id(source_id),
                self._conversation_storage_id(session_id),
                user_id=user_id,
                move_existing=move_existing,
            )

        def _family_member_ids(self, session, family_id):
            ids = super()._family_member_ids(session, family_id)
            if self.non_owner:
                raise OmnigentError(
                    "Only the owner of every session can change the family",
                    code=ErrorCode.FORBIDDEN,
                )
            if self.orphans:
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id.in_(self.orphans),
                    )
                    .values(family_id=None)
                )
            return [member for member in ids if member not in self.orphans]

    store = (
        MappedFamilyStore(f"sqlite:///{tmp_path}/omnigent.db", f"sqlite:///{tmp_path}/conv.db")
        if split
        else MappedFamilyStore(db_uri)
    )

    def new_member() -> str:
        return f"ext-{store.create_conversation().id}"

    source = new_member()
    workers = []
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 2):
        worker = new_member()
        store.add_new_sibling(source, worker, user_id="alice")
        workers.append(worker.removeprefix("ext-"))
    # One free slot, named by the caller's id rather than the stored one.
    store.check_sibling_room(source)
    store.add_new_sibling(source, new_member(), user_id="alice")
    with pytest.raises(OmnigentError, match="Archive finished sessions"):
        store.check_sibling_room(source)

    # A member admission leaves out makes room, and the check writes nothing itself.
    store.orphans = {workers[0]}
    store.check_sibling_room(source)
    assert store.get_conversation(workers[0]).family_id is not None
    store.add_new_sibling(source, new_member(), user_id="alice")
    assert store.get_conversation(workers[0]).family_id is None

    # A caller who doesn't own every member gets admission's refusal, not family-full.
    store.orphans = set()
    store.non_owner = True
    with pytest.raises(OmnigentError) as refused:
        store.check_sibling_room(source)
    with pytest.raises(OmnigentError) as admission:
        store.add_new_sibling(source, new_member(), user_id="alice")
    assert refused.value.code == ErrorCode.FORBIDDEN
    assert (refused.value.code, str(refused.value)) == (
        admission.value.code,
        str(admission.value),
    )


@pytest.mark.parametrize("change", ["detach", "archive"])
def test_sibling_room_check_defers_when_the_source_changes_before_the_lock(
    conversation_store, monkeypatch, change
):
    # A changed source must defer to admission's current-state checks.
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS, sqlalchemy_store

    store = conversation_store
    root = store.create_conversation()
    workers = []
    size = MAX_SESSION_FAMILY_MEMBERS - 1 if change == "detach" else MAX_SESSION_FAMILY_MEMBERS
    for _ in range(size - 1):
        worker = store.create_conversation()
        store.add_new_sibling(root.id, worker.id, user_id="alice")
        workers.append(worker.id)
    source = workers[0]
    locked_check = sqlalchemy_store.run_write_transaction
    interleaved = []

    def change_first(session_maker, operation, callback, **kwargs):
        if operation == "check_sibling_room" and not interleaved:
            interleaved.append(operation)
            if change == "detach":
                store.set_session_nest(source, None, user_id="alice")
                for _ in range(2):
                    store.add_new_sibling(root.id, store.create_conversation().id, user_id="alice")
            else:
                store.update_conversation(source, archived=True)
            assert len(store.get_session_family(root.id)) == MAX_SESSION_FAMILY_MEMBERS
        return locked_check(session_maker, operation, callback, **kwargs)

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", change_first)
    store.check_sibling_room(source)
    assert interleaved
    monkeypatch.undo()
    joined = store.create_conversation()
    if change == "detach":
        store.add_new_sibling(source, joined.id, user_id="alice")
        assert {member.id for member in store.get_session_family(source)} == {source, joined.id}
    else:
        with pytest.raises(OmnigentError, match="no longer available") as refused:
            store.add_new_sibling(source, joined.id, user_id="alice")
        assert refused.value.code == ErrorCode.CONFLICT


@pytest.mark.parametrize("collision", [False, True], ids=["key-member", "fresh-key"])
def test_full_family_protects_its_key_member_and_source(conversation_store, collision):
    # A fresh family key does not identify its starter, so archive order must decide.
    from omnigent.stores.conversation_store import (
        ARCHIVED_AT_LABEL_KEY,
        MAX_SESSION_FAMILY_MEMBERS,
    )

    store = conversation_store
    root = store.create_conversation()
    if collision:
        old_peer = store.create_conversation()
        store.add_new_sibling(root.id, old_peer.id, user_id="alice")
        store.set_session_nest(root.id, None, user_id="alice")
    workers = []
    for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
        worker = store.create_conversation()
        store.add_new_sibling(root.id, worker.id, user_id="alice")
        workers.append(worker.id)
    live_source, archived_worker = workers[:2]
    for session_id, stamp in ((root.id, "100"), (archived_worker, "200")):
        store.update_conversation(session_id, archived=True)
        store.set_labels(session_id, {ARCHIVED_AT_LABEL_KEY: stamp})

    admitted = store.create_conversation()
    store.add_new_sibling(live_source, admitted.id, user_id="alice")

    members = {member.id for member in store.get_session_family(live_source)}
    assert len(members) == MAX_SESSION_FAMILY_MEMBERS
    assert live_source in members and admitted.id in members
    if collision:
        family_key = store.get_conversation(live_source).family_id
        assert family_key != root.id
        assert root.id not in members and archived_worker in members
        assert store.get_conversation(root.id).family_id is None
        next_member = store.create_conversation()
        store.add_new_sibling(live_source, next_member.id, user_id="alice")
        members = {member.id for member in store.get_session_family(live_source)}
        assert live_source in members and next_member.id in members
        assert len(members) == MAX_SESSION_FAMILY_MEMBERS
    else:
        assert root.id in members
    assert archived_worker not in members
    assert store.get_conversation(root.id).archived
    departed = store.get_conversation(archived_worker)
    assert departed.archived and departed.family_id is None


@pytest.mark.parametrize(
    "split_database,retry_from_member,failure_boundary",
    [(False, False, None), (True, False, None), (True, True, None)]
    + [(True, False, boundary) for boundary in ("pin-clear", "membership", "labels", "marker")],
)
def test_failed_family_membership_preserves_source_pin(
    tmp_path, monkeypatch, split_database, retry_from_member, failure_boundary
):
    import asyncio

    from omnigent.server.session_families import complete_sibling_creation
    from omnigent.stores.conversation_store import (
        family_pinned_label_key,
        pinned_label_key,
        sqlalchemy_store,
    )

    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None,
    )
    source = store.create_conversation()
    target = store.create_conversation()
    store.set_labels(source.id, {pinned_label_key("alice"): "123"})
    if failure_boundary is not None:
        # Faults at real commit boundaries must never strand a detached worker's actor pin.
        from sqlalchemy import select

        from omnigent.db import current_query_name
        from omnigent.db.db_models import SqlConversationLabel, current_workspace_id
        from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS

        workers = []
        for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1):
            worker = store.create_conversation()
            store.add_new_sibling(source.id, worker.id, user_id="alice")
            workers.append(worker.id)
        archived_id = workers[-1]
        store.update_conversation(archived_id, archived=True)
        key = family_pinned_label_key("alice")
        pin_before_metadata = []
        ap_commits = 0
        failed = False

        def fail_commit(connection):
            nonlocal ap_commits, failed
            if failed:
                return
            name = current_query_name() or ""
            boundary = None
            if connection.engine is store._conv_engine and name.endswith(
                ".accept_sandbox_profile"
            ):
                ap_commits += 1
                boundary = "pin-clear" if ap_commits == 1 else "labels"
                if ap_commits == 1:
                    pin_before_metadata.append(
                        connection.scalar(
                            select(SqlConversationLabel.value).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == archived_id,
                                SqlConversationLabel.key == key,
                            )
                        )
                    )
            elif connection.engine is store._engine:
                if name.endswith(".create_sibling_membership"):
                    boundary = "membership"
                elif name.endswith(".copy_sibling_labels"):
                    boundary = "marker"
            if boundary == failure_boundary:
                failed = True
                raise RuntimeError("injected commit failure")

        for engine in (store._engine, store._conv_engine):
            event.listen(engine, "commit", fail_commit)
        try:
            with pytest.raises(RuntimeError, match="injected commit failure"):
                asyncio.run(
                    complete_sibling_creation(store, source.id, target.id, user_id="alice")
                )
        finally:
            for engine in (store._engine, store._conv_engine):
                event.remove(engine, "commit", fail_commit)
        assert pin_before_metadata == [None]
        saved = store.get_conversation(archived_id)
        assert saved.archived
        assert saved.family_id == (
            source.id if failure_boundary in ("pin-clear", "membership") else None
        )
        assert (key in saved.labels) == (failure_boundary == "pin-clear")
        assert store.get_conversation(target.id) is None
        retry = store.create_conversation()
        store.add_new_sibling(source.id, retry.id, user_id="alice")
        saved = store.get_conversation(archived_id)
        assert saved.family_id is None and key not in saved.labels
        assert store.get_conversation(retry.id).family_id == source.id
        store.update_conversation(archived_id, archived=False)
        assert archived_id not in {
            row.id for row in store.list_conversations(pinned=True, pinned_owner="alice").data
        }
        return

    original = store._session_immediate

    @contextmanager
    def fail_membership_commit(operation):
        with original(operation) as session:
            yield session
            if operation == "create_sibling_membership":
                raise RuntimeError("metadata commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(
            store,
            "_session_immediate",
            MagicMock(side_effect=fail_membership_commit, engine=original.engine),
        )
        with pytest.raises(RuntimeError, match="metadata commit failed"):
            store.add_new_sibling(source.id, target.id, user_id="alice")
    for session_id in (source.id, target.id):
        saved = store.get_conversation(session_id)
        assert saved.family_id is None
        assert family_pinned_label_key("alice") not in saved.labels
    assert store.get_conversation(source.id).labels[pinned_label_key("alice")] == "123"
    retry_source_id = source.id
    if split_database:
        with monkeypatch.context() as patch:
            patch.setattr(
                sqlalchemy_store,
                "_upsert_prepared_labels",
                MagicMock(side_effect=RuntimeError("label commit failed")),
            )
            with pytest.raises(RuntimeError, match="label commit failed"):
                if retry_from_member:
                    store.add_new_sibling(source.id, target.id, user_id="alice")
                else:
                    asyncio.run(
                        complete_sibling_creation(store, source.id, target.id, user_id="alice")
                    )
        if retry_from_member:
            retry_source_id = target.id
        else:
            assert store.get_conversation(target.id) is None
        assert store.get_conversation(source.id).labels[pinned_label_key("alice")] == "123"
        target = store.create_conversation()
    store.add_new_sibling(retry_source_id, target.id, user_id="alice")
    for member in store.get_session_family(source.id):
        assert member.labels[family_pinned_label_key("alice")] == "123"
        assert pinned_label_key("alice") not in member.labels
    store.set_family_pin(source.id, "", user_id="alice")
    assert not store.list_conversations(pinned=True, pinned_owner="alice").data


@pytest.mark.parametrize("store_name", ["conversation_store", "split_db_conversation_store"])
def test_move_one_session_between_nests(request, store_name, monkeypatch):
    from omnigent.errors import OmnigentError
    from omnigent.stores.conversation_store import family_pinned_label_key, pinned_label_key

    store = request.getfixturevalue(store_name)
    projects = SqlAlchemyProjectStore(store.storage_location)
    projects.create("a" * 32, "Board", None)
    projects.create("d" * 32, "Other board", None)
    clock = [100]
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: clock[0]
    )
    moved = store.create_conversation(host_id="b" * 32, runner_id="c" * 32, workspace="/workspace")
    clock[0] = 200
    head = store.create_conversation()
    peer = store.create_conversation()
    store.add_new_sibling(head.id, peer.id, user_id="owner")
    store.set_conversation_project(head.id, "a" * 32)
    store.set_family_pin(head.id, "123", user_id="owner")
    store.set_session_nest(moved.id, head.id, user_id="owner")
    saved = store.get_conversation(moved.id)
    assert saved.family_id == head.id and saved.project_id == "a" * 32
    assert saved.labels[family_pinned_label_key("owner")] == "123"
    assert (saved.host_id, saved.runner_id, saved.root_conversation_id) == (
        moved.host_id,
        moved.runner_id,
        moved.root_conversation_id,
    )
    assert store.get_session_family(moved.id)[0].id == head.id
    store.set_family_pin(head.id, "234", user_id="owner")
    store.set_conversation_project(head.id, "d" * 32)
    assert store.get_conversation(moved.id).project_id == "d" * 32
    assert store.get_conversation(moved.id).labels[family_pinned_label_key("owner")] == "234"
    other = store.create_conversation()
    store.set_session_nest(moved.id, other.id, user_id="owner")
    assert {row.id for row in store.get_session_family(head.id)} == {head.id, peer.id}
    assert family_pinned_label_key("owner") not in store.get_conversation(moved.id).labels
    store.set_session_nest(other.id, None, user_id="owner")
    assert store.get_conversation(other.id).family_id is None
    store.set_labels(other.id, {pinned_label_key("owner"): "345"})
    fresh = store.create_conversation()
    store.add_new_sibling(other.id, fresh.id, user_id="owner")
    assert store.get_conversation(fresh.id).labels[family_pinned_label_key("owner")] == "345"
    assert store.get_conversation(fresh.id).family_id != store.get_conversation(moved.id).family_id
    child = store.create_conversation(parent_conversation_id=head.id)
    with pytest.raises(OmnigentError):
        store.set_session_nest(child.id, head.id, user_id="owner")
    assert store.get_conversation(child.id).family_id is None

    assert projects.delete("d" * 32, user_id=None)
    assert store.get_conversation(head.id).project_id == "d" * 32
    store.set_session_nest(moved.id, head.id, user_id="owner", fence_project=True)
    nested = store.get_conversation(moved.id)
    assert nested.family_id == head.id and nested.project_id == "d" * 32
    with pytest.raises(OmnigentError, match="Project not found"):
        store.set_conversation_project(head.id, "d" * 32, fence_project=True)

    # Another creation can commit after this caller reads the standalone source.
    later = store.create_conversation()
    from dataclasses import replace

    get_conversation = store.get_conversation
    current_head = get_conversation(head.id)
    assert current_head is not None
    stale_head = replace(current_head, family_id=None)
    with monkeypatch.context() as patch:
        patch.setattr(
            store,
            "get_conversation",
            lambda session_id, **options: (
                stale_head if session_id == head.id else get_conversation(session_id, **options)
            ),
        )
        store.add_new_sibling(head.id, later.id, user_id="owner", fence_project=True)
    assert store.get_conversation(later.id).family_id == head.id
    assert store.get_conversation(later.id).project_id == "d" * 32


@pytest.mark.parametrize("split_database", [False, True])
def test_family_project_move_preserves_ordinary_labels(tmp_path, split_database):
    """Filing and unfiling clear retired labels on every member, preserving ordinary labels."""
    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None,
    )
    source = store.create_conversation(
        labels={RETIRED_PROJECT_LABEL_KEY: "Original", "note": "Source note"}
    )
    sibling = store.create_conversation(
        labels={RETIRED_PROJECT_LABEL_KEY: "Other", "note": "Sibling note"}
    )
    store.add_new_sibling(source.id, sibling.id, user_id="alice")
    for project_id in ("a" * 32, None):
        store.set_labels(source.id, {RETIRED_PROJECT_LABEL_KEY: "Original"})
        store.set_labels(sibling.id, {RETIRED_PROJECT_LABEL_KEY: "Other"})
        assert store.set_conversation_project(source.id, project_id)
        family = store.get_session_family(source.id)
        assert all(member.project_id == project_id for member in family)
        assert all(RETIRED_PROJECT_LABEL_KEY not in member.labels for member in family)
        assert store.get_conversation(source.id).labels["note"] == "Source note"
        assert store.get_conversation(sibling.id).labels["note"] == "Sibling note"


def test_generic_label_writes_cannot_change_family_pins(conversation_store) -> None:
    from omnigent.errors import OmnigentError

    store = conversation_store
    source = store.create_conversation()
    key = "omnigent.family_pinned.alice"
    for operation in (
        lambda: store.create_conversation(labels={key: source.id}),
        lambda: store.set_labels(source.id, {key: source.id}),
        lambda: store.update_conversation_with_changes(source.id, label_updates={key: source.id}),
        lambda: store.delete_label(source.id, key),
    ):
        with pytest.raises(OmnigentError, match="server-owned"):
            operation()


def test_family_membership_is_independent_of_labels(conversation_store) -> None:
    store = conversation_store
    source = store.create_conversation()
    sibling = store.create_conversation()
    key = "omnigent.session_family_id"
    standalone = store.create_conversation(labels={key: source.id})
    assert standalone.family_id is None
    assert [member.id for member in store.get_session_family(standalone.id)] == [standalone.id]
    store.add_new_sibling(source.id, sibling.id, user_id="alice")
    store.set_labels(sibling.id, {key: standalone.id})
    assert store.get_conversation(sibling.id).family_id == source.id
    store.delete_label(sibling.id, key)
    assert {member.id for member in store.get_session_family(sibling.id)} == {
        source.id,
        sibling.id,
    }


@pytest.mark.parametrize("split_database", [False, True])
def test_sqlite_cleanup_archive_holds_metadata_lock_until_archive_commits(
    tmp_path, split_database
):
    from sqlalchemy import create_engine, update

    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id

    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}" if split_database else None,
    )
    SqlAlchemyProjectStore(store.storage_location).create("a" * 32, "Board", None)
    session = store.create_conversation(project_id="a" * 32)
    probe_engine = create_engine(store._engine.url, connect_args={"timeout": 0})
    move_attempt: list[OperationalError | None] = []

    def attempt_move_before_archive_commit(_connection):
        try:
            with probe_engine.begin() as probe:
                probe.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == session.id,
                    )
                    .values(project_id=None)
                )
        except OperationalError as error:
            move_attempt.append(error)
        else:
            move_attempt.append(None)

    event.listen(store._conv_engine, "commit", attempt_move_before_archive_commit)
    try:
        assert store.archive_conversation_if_project(session.id, expected_project_id="a" * 32)
    finally:
        event.remove(store._conv_engine, "commit", attempt_move_before_archive_commit)
        probe_engine.dispose()

    # A move can't land between the project check and the archive's commit.
    assert len(move_attempt) == 1 and isinstance(move_attempt[0], OperationalError), move_attempt
    assert "locked" in str(move_attempt[0]).lower()
    archived = store.get_conversation(session.id)
    assert archived.archived and archived.project_id == "a" * 32
    assert store.set_conversation_project(session.id, None)


def test_unarchive_clears_cleanup_withdrawal_with_mains_label_delete(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Every unarchive runs main's label delete, which also drops cleanup's withdrawal."""
    SqlAlchemyProjectStore(conversation_store.storage_location).create("a" * 32, "Board", None)
    session = conversation_store.create_conversation(project_id="a" * 32)
    assert conversation_store.archive_conversation_if_project(
        session.id, expected_project_id="a" * 32
    )
    archived = conversation_store.get_conversation(session.id)
    withdrawal = project_cleanup_launch_withdrawn(session.id)
    assert archived.labels[ROLE_LAUNCH_WITHDRAWN_LABEL_KEY] == withdrawal
    deleted_keys: list[list[str]] = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if statement.startswith("DELETE FROM conversation_labels"):
            values = parameters.values() if isinstance(parameters, dict) else parameters
            deleted_keys.append([value for value in values if str(value).startswith("omnigent.")])

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        conversation_store.update_conversation(session.id, archived=False)
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)
    # Main's keys exactly: a cleanup key here would change every Factory-off unarchive.
    assert deleted_keys == [
        [ARCHIVED_AT_LABEL_KEY, FACTORY_STOPPED_BY_LABEL_KEY, ROLE_LAUNCH_WITHDRAWN_LABEL_KEY]
    ]
    restored = conversation_store.get_conversation(session.id)
    assert not restored.archived and ROLE_LAUNCH_WITHDRAWN_LABEL_KEY not in restored.labels


def test_cleanup_and_role_withdrawals_keep_each_others_value(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Each withdrawal is written only with its own archive, so neither replaces the other."""
    store = conversation_store
    SqlAlchemyProjectStore(store.storage_location).create("a" * 32, "Board", None)
    withdrawn, control, cleaned = (store.create_conversation(project_id="a" * 32) for _ in "abc")
    for session in (withdrawn, control):
        assert store.archive_conversation_if_runner(
            session.id, expected_runner=session, withdraw_startup=True
        )
    # Cleanup finds the role's archive already in place and writes nothing over its "1".
    assert (
        store.archive_conversation_if_project(
            withdrawn.id, expected_project_id="a" * 32, return_transition=True
        )
        is False
    )
    assert store.get_conversation(withdrawn.id).labels[ROLE_LAUNCH_WITHDRAWN_LABEL_KEY] == "1"
    # A role withdrawal never lands on cleanup's archive.
    assert store.archive_conversation_if_project(cleaned.id, expected_project_id="a" * 32)
    assert (
        store.archive_conversation_if_runner(
            cleaned.id, expected_runner=cleaned, withdraw_startup=True
        )
        is None
    )
    assert store.get_conversation(cleaned.id).labels[ROLE_LAUNCH_WITHDRAWN_LABEL_KEY] == (
        project_cleanup_launch_withdrawn(cleaned.id)
    )
    for session in (withdrawn, control, cleaned):
        store.update_conversation(session.id, archived=False)
    # Unarchived, cleanup's pass leaves what the role's archive alone leaves, as on main.
    assert store.get_conversation(withdrawn.id).labels == store.get_conversation(control.id).labels
    assert ROLE_LAUNCH_WITHDRAWN_LABEL_KEY not in store.get_conversation(cleaned.id).labels


def _enable_factory_binding(store: SqlAlchemyConversationStore, *project_ids: str):
    """Create Factory-enabled projects and resolve launches through cleanup's real resolver."""
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.server.project_session_cleanup import runner_binding_project

    location = store.storage_location
    projects = SqlAlchemyProjectStore(location)
    factory = FactoryRuntime(
        location,
        enabled_for=lambda _owner: True,
        may_be_enabled=lambda: True,
        access_provider=SqlProjectShareProvider(location),
        conversation_store=store,
        project_store=projects,
    )
    for project_id in project_ids:
        projects.create(project_id, f"Board {project_id[0]}", None)
        factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
    store.runner_binding_project = lambda member, read_project: runner_binding_project(
        factory, member, refuse_missing=True, read_project=read_project
    )
    return factory


@pytest.mark.parametrize("shape", ["standalone", "family"])
def test_failed_move_on_split_stores_keeps_the_certified_session_guarded(
    split_db_conversation_store: SqlAlchemyConversationStore, shape: str
) -> None:
    from omnigent.db import current_query_name
    from omnigent.stores.conversation_store import (
        PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
        CleanupArchivedLaunchError,
        project_cleanup_certificate,
    )

    store = split_db_conversation_store
    certified, elsewhere = "a" * 32, "b" * 32
    factory = _enable_factory_binding(store, certified, elsewhere)
    members = [store.create_conversation(project_id=certified)]
    if shape == "family":
        members.append(store.create_conversation(project_id=certified))
        store.add_new_sibling(members[0].id, members[1].id, user_id="owner")
    for member in members:
        store.update_conversation(member.id, archived=True)
        store.set_labels(
            member.id,
            {PROJECT_CLEANUP_COMPLETED_LABEL_KEY: project_cleanup_certificate(certified, "f")},
        )

    def fail_move_commit(_connection) -> None:
        if (current_query_name() or "").endswith(("move_session", "move_session_family")):
            raise RuntimeError("metadata commit failed")

    # The history store commits apart from metadata, so a failed move must change nothing.
    event.listen(store._engine, "commit", fail_move_commit)
    try:
        with pytest.raises(RuntimeError, match="metadata commit failed"):
            store.set_conversation_project(members[0].id, elsewhere, fence_project=True)
    finally:
        event.remove(store._engine, "commit", fail_move_commit)
    for member in members:
        current = store.get_conversation(member.id)
        assert current is not None and current.project_id == certified
        with pytest.raises(CleanupArchivedLaunchError):
            store.set_runner_id(member.id, "c" * 32, launch_binding=current)
    # Once the move commits, the certificate names another project and the resume binds.
    assert store.set_conversation_project(members[0].id, elsewhere, fence_project=True)
    moved = store.get_conversation(members[0].id)
    assert moved is not None and store.set_runner_id(moved.id, "c" * 32, launch_binding=moved)
    factory.close()


@pytest.mark.parametrize("proof", ["withdrawal", "certificate", "owner"])
@pytest.mark.parametrize("bind", ["set_runner_id", "replace_runner_id"])
def test_bind_guard_reads_cleanup_labels_as_a_current_read(
    conversation_store: SqlAlchemyConversationStore, bind: str, proof: str
) -> None:
    """The guard locks the labels it reads, so a MySQL snapshot can't hide cleanup's mark.
    Compiled for MySQL only: SQLite runs no concurrent cleanup to race."""
    from omnigent.stores.conversation_store import (
        PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
        ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
        CleanupArchivedLaunchError,
        project_cleanup_certificate,
    )

    store, project_id = conversation_store, "c" * 32
    factory = _enable_factory_binding(store, project_id)
    session_id = store.create_conversation(project_id=project_id).id
    launch = store.get_conversation(session_id)
    if proof == "withdrawal":
        assert store.archive_conversation_if_project(session_id, expected_project_id=project_id)
    else:
        store.update_conversation(session_id, archived=True)
        launch = store.get_conversation(session_id)
    if proof == "certificate":
        certificate = project_cleanup_certificate(project_id, "f")
        store.set_labels(session_id, {PROJECT_CLEANUP_COMPLETED_LABEL_KEY: certificate})
    guarded_key = (
        ROLE_LAUNCH_WITHDRAWN_LABEL_KEY
        if proof == "withdrawal"
        else PROJECT_CLEANUP_COMPLETED_LABEL_KEY
    )
    reads: list[str] = []

    def record_guard_read(execution) -> None:
        if execution.is_select and guarded_key in (execution.parameters or {}).get("keys", ()):
            reads.append(str(execution.statement.compile(dialect=mysql.dialect())))

    def run_bind() -> None:
        if bind == "set_runner_id":
            assert store.set_runner_id(session_id, "r" * 32, launch_binding=launch)
        else:
            store.replace_runner_id(session_id, "r" * 32, expected_runner=launch)

    event.listen(Session, "do_orm_execute", record_guard_read)
    try:
        if proof == "owner":
            run_bind()
        else:
            refusal = CleanupArchivedLaunchError if bind == "set_runner_id" else ValueError
            with pytest.raises(refusal):
                run_bind()
    finally:
        event.remove(Session, "do_orm_execute", record_guard_read)
    assert reads and all(sql.endswith("FOR UPDATE") for sql in reads), reads
    bound = store.get_conversation(session_id)
    assert bound is not None and bound.runner_id == ("r" * 32 if proof == "owner" else None)
    factory.close()


def test_fork_of_a_cleanup_fenced_session_carries_no_proof(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    from omnigent.stores.conversation_store import (
        PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
        PROJECT_CLEANUP_MEMBER_LABEL_KEY,
        project_cleanup_certificate,
    )

    store = conversation_store
    project_id = "a" * 32
    SqlAlchemyProjectStore(store.storage_location).create(project_id, "Board", None)
    source = store.create_conversation(project_id=project_id)
    store.set_labels(
        source.id,
        {
            PROJECT_CLEANUP_MEMBER_LABEL_KEY: "teardown",
            PROJECT_CLEANUP_COMPLETED_LABEL_KEY: project_cleanup_certificate(project_id, "f"),
        },
    )
    assert store.archive_conversation_if_project(source.id, expected_project_id=project_id)
    proofs = {
        PROJECT_CLEANUP_MEMBER_LABEL_KEY,
        PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
        ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
    }
    assert proofs <= store.get_conversation(source.id).labels.keys()
    for continue_source in (False, True):
        fork = store.fork_conversation(
            source.id, project_id=project_id, continue_source=continue_source
        )
        assert not proofs & fork.labels.keys()
        assert not proofs & store.get_conversation(fork.id).labels.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["off", "on"])
async def test_delete_conversation_d1_raw_bind_limit(
    monkeypatch: pytest.MonkeyPatch, bounded: bool
) -> None:
    """Exercise D1's HTTP parameter limit across AP, metadata, child and journal queries."""
    import sqlite3

    import httpx
    import respx
    import sqlalchemy as sa
    from sqlalchemy_cloudflare_d1 import CloudflareD1Dialect

    from omnigent.db.db_models import (
        SqlComment,
        SqlConversation,
        SqlConversationLabel,
        SqlConversationMetadata,
        SqlHost,
        SqlPolicy,
        SqlSessionJournalEntry,
        SqlSessionJournalHead,
        SqlSessionPermission,
    )
    from omnigent.db.enum_codecs import (
        encode_comment_status,
        encode_policy_scope,
        encode_policy_type,
    )
    from omnigent.db.utils import _engine_cache
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    requests: list[tuple[str, int]] = []

    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql, params = body["sql"], body.get("params", [])
        requests.append((sql, len(params)))
        if sql.split()[0].upper() in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        cursor = backing.execute(sql, params)
        response = _d1_response([col[0] for col in cursor.description or ()], cursor.fetchall())
        response["result"][0]["meta"]["changes"] = max(cursor.rowcount, 0)
        return httpx.Response(200, json=response)

    uri = "cloudflare_d1://acct:token@db"
    with (
        contextlib.closing(
            sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        ) as backing,
        respx.mock() as router,
        contextlib.ExitStack() as stack,
    ):
        router.post(f"{_D1_BASE}/raw").mock(side_effect=raw)
        engine = sa.create_engine(uri)
        stack.callback(engine.dispose)
        assert isinstance(engine.dialect, CloudflareD1Dialect)
        monkeypatch.setitem(_engine_cache, uri, engine)
        for model in (
            SqlConversation,
            SqlConversationItem,
            SqlConversationLabel,
            SqlConversationMetadata,
            SqlHost,
            SqlComment,
            SqlPolicy,
            SqlSessionPermission,
            SqlSessionJournalHead,
            SqlSessionJournalEntry,
        ):
            model.__table__.create(engine)
        store = SqlAlchemyConversationStore(uri)
        # Cross the 95-session metadata boundary while keeping the AP subtree under 100 binds.
        root, *children = [f"{i:032x}" for i in range(1, 98)]
        host = "a" * 32
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlConversation),
                [
                    {
                        "id": cid,
                        "root_conversation_id": root,
                        "parent_conversation_id": None if cid == root else root,
                        "created_at": 1,
                        "updated_at": 1,
                    }
                    for cid in [root, *children]
                ],
            )
            conn.execute(
                sa.insert(SqlConversationMetadata),
                [{"id": cid, "host_id": host, "workspace": "/work"} for cid in [root, *children]],
            )
            child = children[0]
            conn.execute(
                sa.insert(SqlComment),
                [
                    {
                        "id": f"{i:032x}",
                        "conversation_id": child,
                        "path": "a",
                        "body": "b",
                        "status": encode_comment_status("draft"),
                        "start_index": 0,
                        "end_index": 1,
                        "created_at": 1,
                        "updated_at": 1,
                    }
                    for i in range(105)
                ],
            )
            conn.execute(
                sa.insert(SqlPolicy),
                [
                    {
                        "id": f"{i:032x}",
                        "session_id": child,
                        "scope": encode_policy_scope("session"),
                        "name": f"policy-{i}",
                        "type": encode_policy_type("python"),
                        "handler": "mod.fn",
                        "created_at": 1,
                    }
                    for i in range(105)
                ],
            )
            conn.execute(
                sa.insert(SqlSessionPermission),
                [
                    {"user_id": f"user-{i}", "conversation_id": child, "level": 1}
                    for i in range(105)
                ],
            )

        start = len(requests)
        with serving_features({Feature.BOUNDED_STORE_READS} if bounded else set()):
            assert await store.delete_conversation(root, preserve_host_binding=host) is True
        deletes = [sql for sql, _ in requests[start:] if sql.startswith("DELETE")]
        for model in (SqlComment, SqlPolicy, SqlSessionPermission, SqlConversationMetadata):
            assert sum(f"FROM {model.__tablename__} " in sql for sql in deletes) == (
                2 if bounded else 1
            )
        with engine.connect() as conn:
            for model in (SqlConversation, SqlComment, SqlPolicy, SqlSessionPermission):
                assert conn.scalar(sa.select(sa.func.count()).select_from(model)) == 0
            assert conn.execute(
                sa.select(SqlConversationMetadata.id, SqlConversationMetadata.host_id)
            ).all() == [(root, host)]
        assert not [(sql, count) for sql, count in requests if count > 100]


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve", [False, True], ids=["teardown", "reserve"])
@pytest.mark.parametrize("bounded", [False, True], ids=["off", "on"])
async def test_delete_conversation_wide_subtree_parity_and_mysql_hints(
    split_db_conversation_store: SqlAlchemyConversationStore, bounded: bool, preserve: bool
) -> None:
    """The same host and child keys span three metadata batches and two workspaces."""
    import sqlalchemy as sa

    from omnigent.db.db_models import (
        SqlComment,
        SqlConversation,
        SqlConversationLabel,
        SqlConversationMetadata,
        SqlHost,
        SqlPolicy,
        SqlSessionPermission,
        workspace_scope,
    )
    from omnigent.db.enum_codecs import (
        encode_comment_status,
        encode_policy_scope,
        encode_policy_type,
    )
    from omnigent.stores.conversation_store import DeletedConversation

    store = split_db_conversation_store
    ws = 42
    host, project = "a" * 32, "b" * 32
    ids = [f"{i:032x}" for i in range(1, 204)]
    root, *children, grandchild = ids
    labels = {PROJECT_IDENTITY_LABEL_KEY: "role"}

    def seed() -> None:
        with store._conv_engine.begin() as conn:
            conn.execute(
                sa.insert(SqlConversation).values(
                    root_conversation_id=root, created_at=1, updated_at=1
                ),
                [
                    {"id": root, "parent_conversation_id": None},
                    *({"id": cid, "parent_conversation_id": root} for cid in children),
                    {"id": grandchild, "parent_conversation_id": children[-1]},
                ],
            )
            conn.execute(
                sa.insert(SqlConversationLabel).values(
                    key=PROJECT_IDENTITY_LABEL_KEY, value="role", updated_at=1
                ),
                [{"conversation_id": cid} for cid in ids],
            )
        with store._engine.begin() as conn:
            conn.execute(
                sa.insert(SqlHost).values(
                    host_id=host,
                    user_id="owner",
                    name="sandbox",
                    status=1,
                    created_at=1,
                    updated_at=1,
                    sandbox_provider="modal",
                    sandbox_id="sandbox",
                )
            )
            conn.execute(
                sa.insert(SqlConversationMetadata).values(
                    host_id=host, workspace="/work", project_id=project
                ),
                [{"id": cid} for cid in ids],
            )
            conn.execute(
                sa.insert(SqlComment).values(
                    id="c" * 32,
                    path="a",
                    body="b",
                    status=encode_comment_status("draft"),
                    start_index=0,
                    end_index=1,
                    created_at=1,
                    updated_at=1,
                ),
                [{"conversation_id": cid} for cid in ids],
            )
            conn.execute(
                sa.insert(SqlPolicy).values(
                    name="policy",
                    scope=encode_policy_scope("session"),
                    type=encode_policy_type("python"),
                    handler="mod.fn",
                    created_at=1,
                ),
                [{"id": cid, "session_id": cid} for cid in ids],
            )
            conn.execute(
                sa.insert(SqlSessionPermission).values(user_id="viewer", level=1),
                [{"conversation_id": cid} for cid in ids],
            )

    with workspace_scope(ws):
        seed()
    with workspace_scope(ws + 1):
        seed()

    mysql_sql: list[str] = []
    dialect = mysql.dialect()

    def compile_mysql(_conn: Any, clause: Any, *_args: Any) -> None:
        mysql_sql.append(" ".join(str(clause.compile(dialect=dialect)).split()))

    engines = [store._conv_engine, store._engine]
    notified: list[DeletedConversation] = []
    with (
        contextlib.ExitStack() as stack,
        workspace_scope(ws),
        serving_features({Feature.BOUNDED_STORE_READS} if bounded else set()),
    ):
        stack.callback(store.on_delete(notified.extend))
        for engine in engines:
            event.listen(engine, "before_execute", compile_mysql)
            stack.callback(event.remove, engine, "before_execute", compile_mysql)
        with recorded_statements(engines=engines) as statements:
            assert (
                await store.delete_conversation(
                    root, preserve_host_binding=host if preserve else None
                )
                is True
            )

    assert sorted(notified, key=lambda row: row.id) == [
        DeletedConversation(cid, project, labels) for cid in ids
    ]
    # Compare every surviving key, including the exact same IDs in the neighboring workspace.
    survivors = {(ws + 1, cid) for cid in ids}
    with store._conv_engine.connect() as conn:
        for key in (SqlConversation.id, SqlConversationLabel.conversation_id):
            assert set(conn.execute(sa.select(key.table.c.workspace_id, key))) == survivors
    with store._engine.connect() as conn:
        for key in (
            SqlComment.conversation_id,
            SqlPolicy.session_id,
            SqlSessionPermission.conversation_id,
        ):
            assert set(conn.execute(sa.select(key.table.c.workspace_id, key))) == survivors
        meta = SqlConversationMetadata
        bindings = {(workspace, cid, host) for workspace, cid in survivors}
        if preserve:
            bindings.add((ws, root, host))
        assert set(conn.execute(sa.select(meta.workspace_id, meta.id, meta.host_id))) == bindings
        assert dict(
            conn.execute(sa.select(SqlHost.workspace_id, SqlHost.deleted_at.is_not(None))).all()
        ) == {ws: not preserve, ws + 1: False}

    metadata_table = meta.__tablename__
    child_indexes = {
        "comments": "PRIMARY",
        "policies": "ix_policies_scope_session",
        "session_permissions": "ix_session_permissions_conversation_id",
    }
    if not bounded:
        # AP (12), metadata (9 per batch plus optional host teardown), journals (one read
        # per session and one head delete per batch). Each transaction also sets up SQLite.
        work = [s for s in statements if not s.startswith(("PRAGMA", "BEGIN"))]
        budget = 12 + 3 * 9 + (0 if preserve else 2) + len(ids) + 3
        assert len(work) <= budget
        assert len(statements) <= budget + 10 * 3  # 1 AP, 3 metadata, 6 journal transactions
        assert not any("FORCE INDEX" in s or "/*+ INDEX(" in s for s in statements)
        # Journal reads always pin PRIMARY on MySQL, independently of the store flag.
        for sql in mysql_sql:
            assert "/*+ INDEX(" not in sql
            assert (
                "FORCE INDEX" not in sql
                or "FROM session_journal_entries FORCE INDEX (PRIMARY)" in sql
            )
        for table in (*child_indexes, metadata_table):
            assert sum(s.startswith(f"DELETE FROM {table} ") for s in work) == 3
        return

    for table, index in {**child_indexes, "hosts": "PRIMARY"}.items():
        reads = [s for s in mysql_sql if s.startswith("SELECT") and f"FROM {table} " in s]
        assert reads
        for sql in reads:
            assert sql.count(f"FROM {table} FORCE INDEX ({index})") == sql.count(f"FROM {table} ")
    metadata_reads = [
        s for s in mysql_sql if s.startswith("SELECT") and f"FROM {metadata_table} " in s
    ]
    assert len(metadata_reads) == 3 * 3  # host IDs, projects and binding check per batch
    for sql in metadata_reads:
        index = (
            "ix_conversation_metadata_host_id"
            if f"{metadata_table}.host_id =" in sql
            else "PRIMARY"
        )
        assert f"FROM {metadata_table} FORCE INDEX ({index})" in sql
    deletes = [s for s in mysql_sql if s.startswith("DELETE")]
    assert all("FORCE INDEX" not in s for s in deletes)
    for table in (*child_indexes, metadata_table):
        owned = [s for s in deletes if f"FROM {table} " in s]
        assert owned and all(
            s.startswith(f"DELETE /*+ INDEX({table} PRIMARY) */ FROM {table} ") for s in owned
        )
