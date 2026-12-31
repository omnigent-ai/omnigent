"""Tests for :class:`SqlAlchemyPolicyStore`.

Exercises the ``create``, ``get``, ``list_for_session``, ``update``,
and ``delete`` methods against a real SQLite database.
"""

from __future__ import annotations

import base64
import threading
import uuid
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, NamedTuple

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError

from omnigent.db import utils as db_utils
from omnigent.db.db_models import SqlPolicy, current_workspace_id, workspace_scope
from omnigent.db.enum_codecs import encode_policy_scope, encode_policy_type
from omnigent.db.utils import create_small_pool_engine, get_or_create_engine, shared_read_scope
from omnigent.server.feature_flags import Feature
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.policy_store import ManagedSessionPolicy, SessionPolicyNameConflict
from omnigent.stores.policy_store import sqlalchemy_store as sqlalchemy_store_module
from omnigent.stores.policy_store.sqlalchemy_store import (
    SqlAlchemyPolicyStore,
)
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import recorded_statements
from tests.db.test_d1_fts_dialect import d1_engine as d1_engine


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyPolicyStore:
    """A fresh :class:`SqlAlchemyPolicyStore` backed by the test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest fixture.
    :returns: A ready-to-use :class:`SqlAlchemyPolicyStore` instance.
    """
    return SqlAlchemyPolicyStore(db_uri)


@pytest.fixture()
def session_id(db_uri: str) -> str:
    """Create a real conversation row and return its ID.

    Required because ``policies.session_id`` has a FK to
    ``conversations.id`` — raw strings fail the FK check.

    :param db_uri: Per-test SQLite URI.
    :returns: A conversation ID, e.g. ``"d1f9214d74c38b9f9a9db17ed8352dc4"``.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    return conv_store.create_conversation().id


@pytest.fixture()
def other_session_id(db_uri: str) -> str:
    """Create a second conversation row for cross-session isolation tests.

    :param db_uri: Per-test SQLite URI.
    :returns: A conversation ID different from :func:`session_id`.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    return conv_store.create_conversation().id


@contextmanager
def _name_checks(db_uri: str) -> Generator[list[sa.sql.compiler.SQLCompiler], None, None]:
    """Record each policy-id SELECT the store runs, compiled for MySQL."""
    engine = get_or_create_engine(db_uri)
    checks: list[sa.sql.compiler.SQLCompiler] = []

    def record(_connection, _cursor, _statement, _parameters, context, _many) -> None:
        query = context.compiled.statement if context.compiled is not None else None
        if isinstance(query, sa.Select) and [c.name for c in query.selected_columns] == ["id"]:
            checks.append(query.compile(dialect=mysql.dialect()))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield checks
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_name_checks_select_one_id_by_scope_past_same_named_copies(
    db_uri: str,
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """Name checks filter on scope and fetch one id; same names elsewhere never conflict."""
    conversations = SqlAlchemyConversationStore(db_uri)
    other = conversations.create_conversation().id
    store.create(uuid.uuid4().hex, other, "guard", "python", "mod.f")
    store.create(uuid.uuid4().hex, other, "audit", "python", "mod.f")
    store.create_default(uuid.uuid4().hex, "shared", "python", "mod.f")
    local_default = store.create_default(uuid.uuid4().hex, "local", "python", "mod.f")

    with _name_checks(db_uri) as checks:
        store.create("a" * 32, session_id, "guard", "python", "mod.f")
        with pytest.raises(IntegrityError):
            store.create("b" * 32, session_id, "guard", "python", "mod.f")
        store.create("c" * 32, session_id, "other", "python", "mod.f")
        assert store.update("c" * 32, session_id, name="audit") is not None
        with pytest.raises(IntegrityError):
            store.update("c" * 32, session_id, name="guard")
        store.create_default("d" * 32, "guard", "python", "mod.f")
        with pytest.raises(IntegrityError):
            store.create_default("e" * 32, "shared", "python", "mod.f")
        assert store.update_default(local_default.id, name="audit") is not None
        with pytest.raises(IntegrityError):
            store.update_default(local_default.id, name="shared")

    assert len(checks) == 9
    for compiled in checks:
        assert compiled.string.startswith("SELECT policies.id \nFROM policies \nWHERE")
        assert "policies.scope = %s" in compiled.string
        assert compiled.string.endswith("LIMIT %s")
        assert compiled.positiontup is not None
        assert compiled.params[compiled.positiontup[-1]] == 1


# ── create_session_policy ───────────────────────────────────────────────────


def test_create_returns_policy_with_correct_fields(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``create_session_policy`` returns a Policy with all fields echoed back.

    Verifies that the entity round-trips through the ORM layer without
    loss — session_id, handler, and nullable prompt-policy fields all
    map correctly.
    """
    policy = store.create(
        policy_id="21cbc70e914e5189cd9a57cf7d91eaba",
        session_id=session_id,
        name="block_push",
        type="python",
        handler="github_mcp_policy.block_push",
    )

    assert policy.id == "21cbc70e914e5189cd9a57cf7d91eaba"
    assert policy.session_id == session_id
    assert policy.scope == "session"
    assert policy.name == "block_push"
    assert policy.type == "python"
    assert policy.handler == "github_mcp_policy.block_push"
    assert policy.enabled is True
    assert policy.created_at > 0
    assert policy.updated_at is None


def test_create_url_type(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``create_session_policy`` with ``type="url"`` stores an HTTP endpoint handler."""
    policy = store.create(
        policy_id="850f7326576e58d827c93254ddd37859",
        session_id=session_id,
        name="external_eval",
        type="url",
        handler="https://example.com/policies/eval",
    )

    assert policy.type == "url"
    assert policy.handler == "https://example.com/policies/eval"


def test_create_duplicate_name_raises(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``create_session_policy`` with a duplicate ``(session_id, name)`` raises IntegrityError."""
    store.create(
        policy_id="545045eca9c6eb6b4d328f2d4776127d",
        session_id=session_id,
        name="dup_policy",
        type="python",
        handler="mod.func",
    )
    with pytest.raises(IntegrityError):
        store.create(
            policy_id="568e203a2cd253403e2d849333f3a1a9",
            session_id=session_id,
            name="dup_policy",
            type="python",
            handler="mod.func2",
        )


def test_create_same_name_different_sessions(
    store: SqlAlchemyPolicyStore,
    session_id: str,
    other_session_id: str,
) -> None:
    """Two sessions may have policies with the same name."""
    p1 = store.create(
        policy_id="6057393a9ceea2c3beb1260a0b4e7a28",
        session_id=session_id,
        name="shared_name",
        type="python",
        handler="mod.func",
    )
    p2 = store.create(
        policy_id="0813a850ccdb6f9c9ce85258f824cb4e",
        session_id=other_session_id,
        name="shared_name",
        type="python",
        handler="mod.func",
    )

    assert p1.id != p2.id
    assert p1.name == p2.name == "shared_name"


# ── get_session_policy ──────────────────────────────────────────────────────


def test_get_returns_policy(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``get_session_policy`` returns the policy when it belongs to the session."""
    created = store.create(
        policy_id="d091f405442fb649d0ab930564bb4c4e",
        session_id=session_id,
        name="get_policy",
        type="python",
        handler="mod.func",
    )
    fetched = store.get("d091f405442fb649d0ab930564bb4c4e", session_id)

    assert fetched is not None
    assert fetched.id == created.id
    assert fetched.name == "get_policy"


def test_get_returns_none_for_missing(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``get_session_policy`` returns ``None`` when the policy does not exist."""
    assert store.get("087a5ba1a5c50583fc5bd2e3f035d3df", session_id) is None


def test_get_returns_none_for_wrong_session(
    store: SqlAlchemyPolicyStore,
    session_id: str,
    other_session_id: str,
) -> None:
    """``get_session_policy`` returns ``None`` for a different session.

    Prevents cross-session data leakage.
    """
    store.create(
        policy_id="6965422b949aaa2efc377beba6215000",
        session_id=session_id,
        name="owned_policy",
        type="python",
        handler="mod.func",
    )
    assert store.get("6965422b949aaa2efc377beba6215000", other_session_id) is None


# ── list_for_session ────────────────────────────────────────────────────────


def test_list_for_session_returns_policies_in_order(
    store: SqlAlchemyPolicyStore,
    session_id: str,
    other_session_id: str,
) -> None:
    """``list_for_session`` returns policies ordered by ``created_at ASC``.

    Also verifies session isolation — policies from other sessions
    must not appear.
    """
    store.create(
        policy_id="3af4d9de715e3e8b06b2f822970abd4a",
        session_id=session_id,
        name="first",
        type="python",
        handler="mod.a",
    )
    store.create(
        policy_id="3c253fc0ed81800d81cb7cbb6397534f",
        session_id=session_id,
        name="second",
        type="url",
        handler="https://example.com",
    )
    # Different session — should not appear.
    store.create(
        policy_id="a768c0b59d204dfbc4fdacbd5f7ee2c2",
        session_id=other_session_id,
        name="other",
        type="python",
        handler="mod.b",
    )

    policies = store.list_for_session(session_id)

    assert len(policies) == 2
    assert policies[0].name == "first"
    assert policies[1].name == "second"


def test_list_for_session_empty(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``list_for_session`` returns an empty list for a session with no policies."""
    assert store.list_for_session(session_id) == []


# ── update_session_policy ───────────────────────────────────────────────────


def test_update_changes_name(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``update_session_policy`` with ``name=`` changes the name and bumps ``updated_at``."""
    store.create(
        policy_id="bda355216e7cfc74b4a5e99e18a77765",
        session_id=session_id,
        name="old_name",
        type="python",
        handler="mod.func",
    )
    updated = store.update("bda355216e7cfc74b4a5e99e18a77765", session_id, name="new_name")

    assert updated is not None
    assert updated.name == "new_name"
    assert updated.updated_at is not None
    assert updated.updated_at > 0


def test_update_replaces_factory_params_in_one_write(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    store.create(
        policy_id="5f2b8c1d9e0a4b7c8d6e5f4a3b2c1d0e",
        session_id=session_id,
        name="capped",
        type="python",
        handler="mod.func",
        factory_params={"max_cost_usd": 2.0},
    )

    updated = store.update(
        "5f2b8c1d9e0a4b7c8d6e5f4a3b2c1d0e", session_id, factory_params={"max_cost_usd": 5.0}
    )

    assert updated is not None and updated.factory_params == {"max_cost_usd": 5.0}
    persisted = store.get("5f2b8c1d9e0a4b7c8d6e5f4a3b2c1d0e", session_id)
    assert persisted is not None
    assert persisted.factory_params == {"max_cost_usd": 5.0}


def test_update_duplicate_name_raises(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """Renaming onto another policy's name in the same session raises IntegrityError."""
    store.create(
        policy_id="1c7d1c2f6e2f4a0b8d3e5f6a7b8c9d0e",
        session_id=session_id,
        name="first",
        type="python",
        handler="mod.func",
    )
    store.create(
        policy_id="2d8e2d3f7f3f5b1c9e4f6a7b8c9d0e1f",
        session_id=session_id,
        name="second",
        type="python",
        handler="mod.func2",
    )
    with pytest.raises(IntegrityError):
        store.update("2d8e2d3f7f3f5b1c9e4f6a7b8c9d0e1f", session_id, name="first")


def test_update_same_name_different_sessions_ok(
    store: SqlAlchemyPolicyStore,
    session_id: str,
    other_session_id: str,
) -> None:
    """A rename may collide with a name used in a different session."""
    store.create(
        policy_id="3e9f3e4a8a405c2daf5a6b7c8d9e0f1a",
        session_id=other_session_id,
        name="shared",
        type="python",
        handler="mod.func",
    )
    store.create(
        policy_id="4fa04f5b9b516d3eb06b7c8d9e0f1a2b",
        session_id=session_id,
        name="local",
        type="python",
        handler="mod.func2",
    )
    updated = store.update("4fa04f5b9b516d3eb06b7c8d9e0f1a2b", session_id, name="shared")
    assert updated is not None
    assert updated.name == "shared"


def test_session_name_checks_ignore_default_policies(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """A default policy holding a name blocks neither a session create nor a rename onto it."""
    for policy_id, name in (
        ("5ab15a6cac627e4fc17c8d9e0f1a2b3c", "guard"),
        ("6bc26b7dbd738f50d28d9e0f1a2b3c4d", "audit"),
    ):
        store.create_default(policy_id=policy_id, name=name, type="python", handler="mod.f")

    created = store.create(
        policy_id="7cd37c8ece849061e39e0f1a2b3c4d5e",
        session_id=session_id,
        name="guard",
        type="python",
        handler="mod.f",
    )
    assert created.name == "guard"
    store.create(
        policy_id="8de48d9fdf95a172f4af1a2b3c4d5e6f",
        session_id=session_id,
        name="local",
        type="python",
        handler="mod.f",
    )
    renamed = store.update("8de48d9fdf95a172f4af1a2b3c4d5e6f", session_id, name="audit")
    assert renamed is not None and renamed.name == "audit"


def test_session_name_checks_ignore_other_workspaces(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """The same session id and name in another workspace blocks neither a create nor a rename."""
    with workspace_scope(current_workspace_id() + 1):
        for policy_id, name in (
            ("9ef59eafe0a6b283a5b02b3c4d5e6f70", "guard"),
            ("aff6afb0f1b7c394b6c13c4d5e6f7081", "audit"),
        ):
            store.create(
                policy_id=policy_id,
                session_id=session_id,
                name=name,
                type="python",
                handler="mod.f",
            )

    created = store.create(
        policy_id="b0a7b0c102c8d4a5c7d24d5e6f708192",
        session_id=session_id,
        name="guard",
        type="python",
        handler="mod.f",
    )
    assert created.name == "guard"
    store.create(
        policy_id="c1b8c1d213d9e5b6d8e35e6f708192a3",
        session_id=session_id,
        name="local",
        type="python",
        handler="mod.f",
    )
    renamed = store.update("c1b8c1d213d9e5b6d8e35e6f708192a3", session_id, name="audit")
    assert renamed is not None and renamed.name == "audit"


def test_update_changes_enabled(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``update_session_policy`` with ``enabled=False`` disables the policy."""
    store.create(
        policy_id="a47e5adf5d657541bfab9cf3ddc212fa",
        session_id=session_id,
        name="toggle_policy",
        type="python",
        handler="mod.func",
    )
    updated = store.update("a47e5adf5d657541bfab9cf3ddc212fa", session_id, enabled=False)

    assert updated is not None
    assert updated.enabled is False


def test_update_changes_handler(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``update_session_policy`` with ``handler=`` changes the handler path."""
    store.create(
        policy_id="9a054e5f00dd887f19433ce8e4bac50e",
        session_id=session_id,
        name="handler_policy",
        type="python",
        handler="mod.old_func",
    )
    updated = store.update("9a054e5f00dd887f19433ce8e4bac50e", session_id, handler="mod.new_func")

    assert updated is not None
    assert updated.handler == "mod.new_func"


def test_update_noop_does_not_bump_timestamp(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``update_session_policy`` with no changes does not bump ``updated_at``."""
    store.create(
        policy_id="3149668342eedf489ffc3186ea5bff28",
        session_id=session_id,
        name="noop_policy",
        type="python",
        handler="mod.func",
    )
    updated = store.update("3149668342eedf489ffc3186ea5bff28", session_id)

    assert updated is not None
    assert updated.updated_at is None


def test_update_returns_none_for_missing(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``update_session_policy`` returns ``None`` when the policy does not exist."""
    assert store.update("ef6cdebfba3f61098ef9d109f3a75a05", session_id, name="x") is None


def test_update_returns_none_for_wrong_session(
    store: SqlAlchemyPolicyStore,
    session_id: str,
    other_session_id: str,
) -> None:
    """``update_session_policy`` returns ``None`` for a different session."""
    store.create(
        policy_id="c7a1ffd25a9c5a71e2bccef623dabfcd",
        session_id=session_id,
        name="xsess_policy",
        type="python",
        handler="mod.func",
    )
    assert (
        store.update("c7a1ffd25a9c5a71e2bccef623dabfcd", other_session_id, enabled=False) is None
    )


# ── delete_session_policy ───────────────────────────────────────────────────


def test_delete_removes_policy(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``delete_session_policy`` removes the policy and returns ``True``."""
    store.create(
        policy_id="8b733f758f705ef3e4ca2595c24928ff",
        session_id=session_id,
        name="to_delete",
        type="python",
        handler="mod.func",
    )
    assert store.delete("8b733f758f705ef3e4ca2595c24928ff", session_id) is True
    assert store.get("8b733f758f705ef3e4ca2595c24928ff", session_id) is None


def test_delete_idempotent(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """``delete_session_policy`` on a missing policy returns ``False``."""
    assert store.delete("ef6cdebfba3f61098ef9d109f3a75a05", session_id) is False


def test_delete_wrong_session(
    store: SqlAlchemyPolicyStore,
    session_id: str,
    other_session_id: str,
) -> None:
    """``delete_session_policy`` returns ``False`` for a different session."""
    store.create(
        policy_id="280d6902ae146405886c3f44b6218ed8",
        session_id=session_id,
        name="xdel_policy",
        type="python",
        handler="mod.func",
    )
    assert store.delete("280d6902ae146405886c3f44b6218ed8", other_session_id) is False
    assert store.get("280d6902ae146405886c3f44b6218ed8", session_id) is not None


# ── Default (server-wide) policy methods ──────────────────────────────────────


def test_create_default_returns_policy(store: SqlAlchemyPolicyStore) -> None:
    """create_default inserts a server-wide policy with session_id=None."""
    policy = store.create_default(
        policy_id="d6e3889d86599a09d266a5ec5b5fb31f",
        name="default_block",
        type="python",
        handler="mod.default_handler",
    )
    assert policy.id == "d6e3889d86599a09d266a5ec5b5fb31f"
    assert policy.session_id is None
    assert policy.scope == "default"
    assert policy.name == "default_block"
    assert policy.type == "python"
    assert policy.handler == "mod.default_handler"
    assert policy.enabled is True
    assert policy.created_at > 0
    assert policy.updated_at is None


def test_create_default_with_factory_params(store: SqlAlchemyPolicyStore) -> None:
    """create_default stores factory_params as JSON."""
    policy = store.create_default(
        policy_id="9bcde4e26c73ca5a771e9348ef473825",
        name="parameterized",
        type="python",
        handler="mod.func",
        factory_params={"threshold": 0.5, "mode": "strict"},
    )
    assert policy.factory_params == {"threshold": 0.5, "mode": "strict"}


def test_create_default_with_created_by(store: SqlAlchemyPolicyStore) -> None:
    """create_default stores the created_by field."""
    policy = store.create_default(
        policy_id="f26ce3338728ddfb93a1a548d0ed03e5",
        name="audited",
        type="python",
        handler="mod.func",
        created_by="admin@example.com",
    )
    assert policy.created_by == "admin@example.com"


def test_create_default_duplicate_name_raises(store: SqlAlchemyPolicyStore) -> None:
    """create_default with a duplicate name raises IntegrityError."""
    store.create_default(
        policy_id="30ef9eac105234195d267465c6e27eff",
        name="unique_default",
        type="python",
        handler="mod.func",
    )
    with pytest.raises(IntegrityError):
        store.create_default(
            policy_id="b7355b4ee664fda76c12eea17a1d07ae",
            name="unique_default",
            type="python",
            handler="mod.func2",
        )


def test_create_default_same_name_as_session_policy_ok(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """A default policy may share a name with a session-scoped policy."""
    store.create(
        policy_id="28cb2620dd5d5ba3cb7560b76843cc03",
        session_id=session_id,
        name="shared_name",
        type="python",
        handler="mod.func",
    )
    default = store.create_default(
        policy_id="4897f0f26bbf333ebb62fe5ed5c6f199",
        name="shared_name",
        type="python",
        handler="mod.default_func",
    )
    assert default.session_id is None


def test_get_default_returns_policy(store: SqlAlchemyPolicyStore) -> None:
    """get_default fetches a default policy by ID."""
    store.create_default(
        policy_id="edac9ea84a69598e9ccb73c3336c8031",
        name="fetchable",
        type="python",
        handler="mod.func",
    )
    fetched = store.get_default("edac9ea84a69598e9ccb73c3336c8031")
    assert fetched is not None
    assert fetched.id == "edac9ea84a69598e9ccb73c3336c8031"
    assert fetched.name == "fetchable"


def test_get_default_returns_none_for_missing(store: SqlAlchemyPolicyStore) -> None:
    """get_default returns None when policy does not exist."""
    assert store.get_default("ab7b605870f3262e4176d537fff85e35") is None


def test_get_default_returns_none_for_session_policy(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """get_default returns None for a session-scoped policy."""
    store.create(
        policy_id="6a59a557f19ec1d10d08765fc49f4418",
        session_id=session_id,
        name="session_only",
        type="python",
        handler="mod.func",
    )
    assert store.get_default("6a59a557f19ec1d10d08765fc49f4418") is None


def test_list_defaults_returns_all_in_order(store: SqlAlchemyPolicyStore) -> None:
    """list_defaults returns all default policies ordered by created_at ASC."""
    store.create_default(
        policy_id="c403c06c83b3dc07d28c88443ec88e3d", name="first", type="python", handler="mod.a"
    )
    store.create_default(
        policy_id="e168997069dd3cb0a9863963a5a50e12", name="second", type="python", handler="mod.b"
    )
    defaults = store.list_defaults()
    assert len(defaults) == 2
    assert defaults[0].name == "first"
    assert defaults[1].name == "second"


def test_list_defaults_excludes_session_policies(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """list_defaults does not return session-scoped policies."""
    store.create(
        policy_id="f3e2af0e0194687a8b55783bcab39d8a",
        session_id=session_id,
        name="session_pol",
        type="python",
        handler="mod.func",
    )
    store.create_default(
        policy_id="2bff8a0a808c93bc1ed430d4115029f2",
        name="default_only",
        type="python",
        handler="mod.func",
    )
    defaults = store.list_defaults()
    assert len(defaults) == 1
    assert defaults[0].name == "default_only"


def test_list_defaults_empty(store: SqlAlchemyPolicyStore) -> None:
    """list_defaults returns empty list when no default policies exist."""
    assert store.list_defaults() == []


def _default_rows(count: int) -> list[dict[str, Any]]:
    # Reverse insertion order and interleave equal timestamps across page boundaries.
    return [
        {
            "id": f"{index:032x}",
            "name": f"default-{index}",
            "session_id": None,
            "scope": encode_policy_scope("default"),
            "created_at": (index * 7) % 11,
            "type": encode_policy_type("python"),
            "handler": "mod.func",
            "factory_params": '{"threshold": 3}' if index % 2 else None,
            "enabled": bool(index % 3),
        }
        for index in reversed(range(count))
    ]


class _PolicyRead(NamedTuple):
    sql: str
    parameters: Any
    mysql_sql: str
    transaction: sa.engine.Transaction


@contextmanager
def _policy_reads(engine: sa.Engine) -> Generator[list[_PolicyRead], None, None]:
    reads: list[_PolicyRead] = []

    def capture(conn, _cursor, statement, parameters, context, _many) -> None:
        if "FROM policies" in statement:
            transaction = conn.get_transaction()
            assert transaction is not None
            mysql_sql = str(context.compiled.statement.compile(dialect=mysql.dialect()))
            reads.append(_PolicyRead(statement, parameters, mysql_sql, transaction))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield reads
    finally:
        event.remove(engine, "before_cursor_execute", capture)


@pytest.mark.parametrize(
    ("ordinary", "legacy"),
    [(0, 0), (1, 0), (499, 0), (500, 0), (501, 0), (1050, 0), (500, 1), (0, 500), (501, 502)],
)
def test_list_defaults_page_boundaries(
    store: SqlAlchemyPolicyStore, ordinary: int, legacy: int
) -> None:
    engine = store._engine
    rows = _default_rows(ordinary + legacy)
    # A full legacy page ends inside one session, followed by a smaller id in another.
    for index, row in enumerate(rows[:legacy]):
        row["session_id"] = ("22" if index == legacy - 1 else "11") * 16
    if rows:
        with engine.begin() as conn:
            conn.execute(sa.insert(SqlPolicy), rows)
        store.create("ee" * 16, "11" * 16, "session-only", "python", "mod.func")

    with serving_features(set()) as active:
        with (
            recorded_statements(engines=[engine]) as statements,
            _policy_reads(engine) as off_reads,
        ):
            off = store.list_defaults()
        active.add(Feature.BOUNDED_STORE_READS_P1)
        with _policy_reads(engine) as pages:
            on = store.list_defaults()

    expected = sorted(rows, key=lambda row: (row["created_at"], row["id"]))
    assert [policy.id for policy in off] == [row["id"] for row in expected]
    assert on == off
    # Only SQLite's per-session PRAGMAs are outside the one-statement budget.
    (query,) = [sql for sql in statements if not sql.startswith("PRAGMA ")]
    assert (
        query.startswith("SELECT ")
        and "ORDER BY policies.created_at ASC, policies.id ASC" in query
    )
    assert "LIMIT" not in query and "FORCE INDEX" not in query
    (off_read,) = off_reads
    assert "FORCE INDEX" not in off_read.mysql_sql

    # Each exact multiple needs an empty tail probe, including the empty slice.
    assert sum("policies.session_id IS NULL" in page.sql for page in pages) == ordinary // 500 + 1
    assert (
        sum("policies.session_id IS NOT NULL" in page.sql for page in pages) == legacy // 500 + 1
    )
    assert len(pages) == ordinary // 500 + legacy // 500 + 2
    hint = "FORCE INDEX (ix_policies_scope_session)"
    for page in pages:
        assert "LIMIT" in page.sql
        assert hint in page.mysql_sql
        if engine.dialect.name == "mysql":
            assert hint in page.sql
        else:
            assert "FORCE INDEX" not in page.sql
    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            for page in pages:
                assert page.parameters[-2:] == (500, 0)
                plan = str(
                    conn.exec_driver_sql("EXPLAIN QUERY PLAN " + page.sql, page.parameters).all()
                )
                assert "SEARCH policies USING INDEX ix_policies_scope_session" in plan
                assert "TEMP B-TREE" not in plan


def test_list_defaults_workspace_isolation(store: SqlAlchemyPolicyStore) -> None:
    ws = current_workspace_id()
    for workspace in (ws, ws + 1):
        with workspace_scope(workspace), store._engine.begin() as conn:
            # Overlap primary keys across tenants, including on the continuation page.
            rows = _default_rows(502)
            rows[0]["session_id"] = "11" * 16
            conn.execute(sa.insert(SqlPolicy), rows)
    for workspace in (ws, ws + 1):
        with workspace_scope(workspace), serving_features(set()) as active:
            off = store.list_defaults()
            active.add(Feature.BOUNDED_STORE_READS_P1)
            assert store.list_defaults() == off
            assert len(off) == 502
            assert {policy.workspace_id for policy in off} == {workspace}


@contextmanager
def _policy_store_on(engine: sa.Engine) -> Generator[SqlAlchemyPolicyStore, None, None]:
    uri = engine.url.render_as_string(hide_password=False)
    previous = db_utils._engine_cache.get(uri)
    db_utils._engine_cache[uri] = engine
    try:
        store = SqlAlchemyPolicyStore(uri)
        assert store._engine is engine
        yield store
    finally:
        if previous is None:
            db_utils._engine_cache.pop(uri)
        else:
            db_utils._engine_cache[uri] = previous


def test_list_defaults_releases_shared_read_between_pages(db_uri: str) -> None:
    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    try:
        with _policy_store_on(engine) as store, serving_features(set()) as active:
            with engine.begin() as conn:
                conn.execute(sa.insert(SqlPolicy), _default_rows(1050))
            with shared_read_scope(), _policy_reads(engine) as reads:
                off = store.list_defaults()
                (warm,) = reads
                assert warm.transaction.is_active
                active.add(Feature.BOUNDED_STORE_READS_P1)
                assert store.list_defaults() == off
                # Three data pages plus the empty non-NULL probe each release the only checkout.
                assert len(reads) == 5
                assert len({read.transaction for read in reads}) == 5
                assert all(not read.transaction.is_active for read in reads)
                assert store.get_default(off[0].id) == off[0]
                assert reads[-1].transaction.is_active
            assert not reads[-1].transaction.is_active
    finally:
        engine.dispose()


@pytest.mark.parametrize("legacy", [False, True], ids=["ordinary", "mixed"])
def test_list_defaults_d1_ties(d1_engine: sa.Engine, legacy: bool) -> None:
    # The D1 fixture serves the real dialect's /raw requests with respx and in-memory SQLite.
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    assert isinstance(d1_engine.dialect, CloudflareD1Dialect)
    rows = _default_rows(501)
    # '/' sorts before 'A' on the wire even though ff sorts after 00 in Python.
    rows.append(
        dict(rows[-1], id="ff" * 16, name="tied", session_id="ab" * 16 if legacy else None)
    )
    SqlPolicy.metadata.tables[SqlPolicy.__tablename__].create(d1_engine)
    with d1_engine.begin() as conn:
        conn.execute(sa.insert(SqlPolicy), rows)

    with _policy_store_on(d1_engine) as store, serving_features(set()) as active:
        with _policy_reads(d1_engine) as reads:
            off = store.list_defaults()
            active.add(Feature.BOUNDED_STORE_READS_P1)
            on = store.list_defaults()
    assert len(reads) == 4
    assert all(len(read.parameters) <= 100 for read in reads)
    expected = sorted(
        rows, key=lambda row: (row["created_at"], base64.b64encode(bytes.fromhex(row["id"])))
    )
    assert [policy.id for policy in off] == [row["id"] for row in expected]
    assert on == off


def test_update_default_changes_name(store: SqlAlchemyPolicyStore) -> None:
    """update_default with name= changes the name and bumps updated_at."""
    store.create_default(
        policy_id="11f91e658f317b54d430ec7c45186f14",
        name="old_name",
        type="python",
        handler="mod.func",
    )
    updated = store.update_default("11f91e658f317b54d430ec7c45186f14", name="new_name")
    assert updated is not None
    assert updated.name == "new_name"
    assert updated.updated_at is not None


def test_update_default_changes_handler(store: SqlAlchemyPolicyStore) -> None:
    """update_default with handler= changes the handler."""
    store.create_default(
        policy_id="20bb4920c807fa9012956b59ae70c00f",
        name="handler_pol",
        type="python",
        handler="mod.old_func",
    )
    updated = store.update_default("20bb4920c807fa9012956b59ae70c00f", handler="mod.new_func")
    assert updated is not None
    assert updated.handler == "mod.new_func"


def test_update_default_changes_enabled(store: SqlAlchemyPolicyStore) -> None:
    """update_default with enabled=False disables the policy."""
    store.create_default(
        policy_id="9c22a1b2dfcfb077e9aedd1ef51c83f2",
        name="toggle_default",
        type="python",
        handler="mod.func",
    )
    updated = store.update_default("9c22a1b2dfcfb077e9aedd1ef51c83f2", enabled=False)
    assert updated is not None
    assert updated.enabled is False


def test_update_default_noop_does_not_bump_timestamp(store: SqlAlchemyPolicyStore) -> None:
    """update_default with no changes does not bump updated_at."""
    store.create_default(
        policy_id="f9af01a46b13c2b85c1f2c78ef637de2",
        name="noop_pol",
        type="python",
        handler="mod.func",
    )
    updated = store.update_default("f9af01a46b13c2b85c1f2c78ef637de2")
    assert updated is not None
    assert updated.updated_at is None


def test_update_default_returns_none_for_missing(store: SqlAlchemyPolicyStore) -> None:
    """update_default returns None when policy does not exist."""
    assert store.update_default("ab7b605870f3262e4176d537fff85e35", name="x") is None


def test_update_default_returns_none_for_session_policy(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """update_default returns None for a session-scoped policy."""
    store.create(
        policy_id="088193fca01626315b9eb95e3386d419",
        session_id=session_id,
        name="not_default",
        type="python",
        handler="mod.func",
    )
    assert store.update_default("088193fca01626315b9eb95e3386d419", name="new") is None


def test_update_default_duplicate_name_raises(store: SqlAlchemyPolicyStore) -> None:
    """update_default rejects a name that collides with another default."""
    store.create_default(
        policy_id="38ffbd2a7ed69c629bc17fb1b3f8ec04",
        name="name_a",
        type="python",
        handler="mod.func",
    )
    store.create_default(
        policy_id="c3d271f156340112c2b47aeeedabbe92",
        name="name_b",
        type="python",
        handler="mod.func",
    )
    with pytest.raises(IntegrityError):
        store.update_default("c3d271f156340112c2b47aeeedabbe92", name="name_a")


def test_delete_default_removes_policy(store: SqlAlchemyPolicyStore) -> None:
    """delete_default removes the policy and returns True."""
    store.create_default(
        policy_id="7b26ccf04a2a0b3d35d7df2644362cef",
        name="to_delete",
        type="python",
        handler="mod.func",
    )
    assert store.delete_default("7b26ccf04a2a0b3d35d7df2644362cef") is True
    assert store.get_default("7b26ccf04a2a0b3d35d7df2644362cef") is None


def test_delete_default_idempotent(store: SqlAlchemyPolicyStore) -> None:
    """delete_default on a missing policy returns False."""
    assert store.delete_default("ab7b605870f3262e4176d537fff85e35") is False


def test_delete_default_rejects_session_policy(
    store: SqlAlchemyPolicyStore,
    session_id: str,
) -> None:
    """delete_default returns False for a session-scoped policy."""
    store.create(
        policy_id="8e2f6fb3fda2fb90e2c97fcb29940858",
        session_id=session_id,
        name="cant_delete_as_default",
        type="python",
        handler="mod.func",
    )
    assert store.delete_default("8e2f6fb3fda2fb90e2c97fcb29940858") is False


# ── sync_managed ─────────────────────────────────────────────


def _managed(session_id: str, name: str) -> ManagedSessionPolicy:
    return ManagedSessionPolicy(
        policy_id=uuid.uuid5(uuid.NAMESPACE_URL, f"managed:{session_id}:{name}").hex,
        name=name,
        handler="pkg.mod.fn",
        factory_params={"limit": 3},
    )


def _manages(session_id: str) -> Callable[[str, str], bool]:
    return lambda policy_id, name: policy_id == _managed(session_id, name).policy_id


def test_two_first_syncs_of_the_same_policies_both_succeed(
    store: SqlAlchemyPolicyStore, session_id: str
) -> None:
    """Racing syncs converge on one row each, whichever insert the database lets through."""
    wanted = [_managed(session_id, "ask"), _managed(session_id, "no_deploy")]
    start = threading.Barrier(2)

    def sync() -> int:
        start.wait(timeout=10)
        return store.sync_managed(session_id, wanted, manages=_manages(session_id))

    with ThreadPoolExecutor(max_workers=2) as pool:
        changed = [future.result(timeout=60) for future in [pool.submit(sync), pool.submit(sync)]]

    # One sync wrote the rows and the other found them written; neither failed.
    assert sorted(changed) == [0, 2]
    assert sorted(policy.name for policy in store.list_for_session(session_id)) == [
        "ask",
        "no_deploy",
    ]


def test_a_sync_that_loses_the_insert_race_reads_the_winners_rows(
    store: SqlAlchemyPolicyStore, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loser's duplicate-key failure, as a database without write serialization reports it."""
    wanted = [_managed(session_id, "ask")]
    real = sqlalchemy_store_module.run_write_transaction
    attempts: list[str] = []

    def lose_the_first_insert(maker: Any, name: str, callback: Any, **kwargs: Any) -> Any:
        attempts.append(name)
        if len(attempts) == 1:
            # The other sync commits first; this one's insert then hits its row.
            real(maker, name, callback, **kwargs)
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        return real(maker, name, callback, **kwargs)

    monkeypatch.setattr(sqlalchemy_store_module, "run_write_transaction", lose_the_first_insert)

    assert store.sync_managed(session_id, wanted, manages=_manages(session_id)) == 0
    assert len(attempts) == 2
    assert [policy.name for policy in store.list_for_session(session_id)] == ["ask"]


def test_a_sync_reports_a_name_held_by_another_policy_apart_from_a_lost_race(
    store: SqlAlchemyPolicyStore, session_id: str
) -> None:
    store.create(
        policy_id="f" * 32, session_id=session_id, name="ask", type="python", handler="pkg.mod.fn"
    )

    with pytest.raises(SessionPolicyNameConflict) as conflict:
        store.sync_managed(session_id, [_managed(session_id, "ask")], manages=_manages(session_id))

    assert conflict.value.name == "ask"
    assert [policy.id for policy in store.list_for_session(session_id)] == ["f" * 32]
