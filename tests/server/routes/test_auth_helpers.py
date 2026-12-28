"""Tests for the combined permission helper in ``_auth_helpers``.

Focused on :func:`require_access_and_level`, which folds ``require_access``
and ``get_permission_level`` into a single resolution. The behaviour it must
preserve is the 403-vs-404 distinction, the admin bypass, sub-agent parent
delegation, and the effective direct/public permission level — all exercised
here against real SQLite-backed stores (no mocks) so the resolution matches
production exactly.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from omnigent.entities.agent import Agent
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    UnifiedAuthProvider,
    delegated_path_allowed,
)
from omnigent.server.routes import _auth_helpers
from omnigent.server.routes._auth_helpers import (
    can_mutate_session_agent,
    is_session_owner,
    require_access,
    require_access_and_level,
    require_agent_owner,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)

ALICE = "alice@test.com"
BOB = "bob@test.com"


def _session_agent(
    created_by: str | None, session_id: str = "s0000000000000000000000000000001"
) -> Agent:
    """Build a session-scoped :class:`Agent` for owner-check tests."""
    return Agent(
        id="a0000000000000000000000000000009",
        created_at=1,
        name="scoped",
        bundle_location="ag/loc",
        session_id=session_id,
        created_by=created_by,
    )


@pytest.fixture()
def perm_store(db_uri: str) -> SqlAlchemyPermissionStore:
    """A fresh permission store on the per-test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest.
    :returns: A ready :class:`SqlAlchemyPermissionStore`.
    """
    return SqlAlchemyPermissionStore(db_uri)


@pytest.fixture()
def conv_store(db_uri: str) -> SqlAlchemyConversationStore:
    """A fresh conversation store on the per-test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest.
    :returns: A ready :class:`SqlAlchemyConversationStore`.
    """
    return SqlAlchemyConversationStore(db_uri)


@pytest.mark.asyncio
async def test_owner_gets_level_and_conversation(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """An owner is allowed and the fetched conversation is returned for reuse.

    The returned ``conversation`` is what lets the snapshot skip its own
    ``get_conversation`` read — assert it is the same session, not ``None``.
    """
    conv = conv_store.create_conversation()
    perm_store.ensure_user(ALICE)
    perm_store.grant(ALICE, conv.id, LEVEL_OWNER)

    access = await require_access_and_level(ALICE, conv.id, LEVEL_READ, perm_store, conv_store)

    assert access.level == LEVEL_OWNER, (
        f"owner must report level {LEVEL_OWNER}, got {access.level}"
    )
    assert access.conversation is not None, (
        "the conversation must be returned so the snapshot can reuse it"
    )
    assert access.conversation.id == conv.id


@pytest.mark.asyncio
async def test_no_access_raises_404_not_403(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """Bob, with no grant on Alice's session, gets 404 — not a 403 oracle.

    Returning 403 would confirm the session exists; 404 keeps existence
    hidden from a user with no access at all.
    """
    conv = conv_store.create_conversation()
    perm_store.ensure_user(ALICE)
    perm_store.ensure_user(BOB)
    perm_store.grant(ALICE, conv.id, LEVEL_OWNER)

    with pytest.raises(OmnigentError) as exc:
        await require_access_and_level(BOB, conv.id, LEVEL_READ, perm_store, conv_store)

    assert exc.value.code == ErrorCode.NOT_FOUND, f"no-access must be 404, got {exc.value.code}"


@pytest.mark.asyncio
async def test_insufficient_level_raises_403(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """A read-only user asking for edit gets 403 (has access, not enough)."""
    conv = conv_store.create_conversation()
    perm_store.ensure_user(BOB)
    perm_store.grant(BOB, conv.id, LEVEL_READ)

    with pytest.raises(OmnigentError) as exc:
        await require_access_and_level(BOB, conv.id, LEVEL_EDIT, perm_store, conv_store)

    assert exc.value.code == ErrorCode.FORBIDDEN, (
        f"insufficient level must be 403, got {exc.value.code}"
    )


@pytest.mark.asyncio
async def test_admin_allowed_and_bypasses_conversation_fetch(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """Admin is allowed at OWNER level and does not fetch the conversation.

    Mirrors ``check_session_access``'s admin short-circuit: ``conversation``
    is ``None`` (no lookup happened), and the level is ``LEVEL_OWNER``.
    """
    conv = conv_store.create_conversation()
    perm_store.ensure_user("root@test.com", is_admin=True)

    access = await require_access_and_level(
        "root@test.com", conv.id, LEVEL_OWNER, perm_store, conv_store
    )

    assert access.level == LEVEL_OWNER
    assert access.conversation is None, (
        "admin path must not fetch the conversation (it bypasses the lookup)"
    )


@pytest.mark.asyncio
async def test_public_edit_elevates_displayed_level_without_granting_owner(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """The displayed level agrees with authorization after capping a public grant."""
    from omnigent.server.sharing_settings import PublicSharingMaxLevel, public_sharing_policy_scope

    conv = conv_store.create_conversation()
    perm_store.ensure_user(ALICE)
    perm_store.ensure_user(RESERVED_USER_PUBLIC)
    perm_store.grant(ALICE, conv.id, LEVEL_READ)  # user: read
    perm_store.grant(RESERVED_USER_PUBLIC, conv.id, LEVEL_OWNER)  # public: owner

    with public_sharing_policy_scope(lambda: PublicSharingMaxLevel.EDIT):
        access = await require_access_and_level(ALICE, conv.id, LEVEL_EDIT, perm_store, conv_store)
        assert perm_store.get_permission_level(ALICE, conv.id) == LEVEL_EDIT
        assert not perm_store.check_access(ALICE, conv.id, LEVEL_OWNER)

    # Allowed (no raise) because the public grant satisfies EDIT ...
    assert access.conversation is not None
    assert access.conversation.id == conv.id, "must reuse the asked-for session"
    assert access.level == LEVEL_EDIT


@pytest.mark.asyncio
async def test_sub_agent_delegates_access_to_parent(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """A sub-agent session inherits access from its parent's grant.

    The user has a grant on the parent only; access to the sub-agent must
    be allowed via parent delegation, while the displayed level (a direct
    lookup on the sub-agent) stays ``None`` — unchanged from today.
    """
    parent = conv_store.create_conversation()
    child = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="summarizer",
    )
    perm_store.ensure_user(ALICE)
    perm_store.grant(ALICE, parent.id, LEVEL_OWNER)

    access = await require_access_and_level(ALICE, child.id, LEVEL_READ, perm_store, conv_store)

    assert access.conversation is not None
    assert access.conversation.id == child.id, "snapshot reuses the sub-agent row"
    # Displayed level is the direct grant on the sub-agent (none granted).
    assert access.level is None, "displayed level is the sub-agent's own grant, which is None here"


@pytest.mark.asyncio
async def test_access_check_returns_its_row_without_changing_a_decision(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """``read_conversation`` returns the stored row and decides exactly as the plain check.

    Covers the rows that aren't simply the requested id's: a sub-agent, whose access comes
    from its parent's grant, and a dashed spelling of a stored bare-hex id, where the check
    reads its own row by the requested spelling.
    """
    parent = conv_store.create_conversation()
    child = conv_store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, sub_agent_name="summarizer"
    )
    stranger = "carol@example.test"
    for user in (ALICE, BOB, stranger):
        perm_store.ensure_user(user)
    perm_store.grant(ALICE, parent.id, LEVEL_EDIT)
    perm_store.grant(BOB, parent.id, LEVEL_READ)
    expected = {ALICE: None, BOB: ErrorCode.FORBIDDEN, stranger: ErrorCode.NOT_FOUND}

    for stored in (parent, child):
        for requested in (stored.id, str(uuid.UUID(hex=stored.id))):
            for user, refusal in expected.items():
                outcomes = []
                for read_conversation in (False, True):
                    try:
                        row = await require_access(
                            user,
                            requested,
                            LEVEL_EDIT,
                            perm_store,
                            conv_store,
                            read_conversation=read_conversation,
                        )
                    except OmnigentError as exc:
                        outcomes.append(exc.code)
                        continue
                    outcomes.append(None)
                    returned = row.id if row is not None else None
                    assert returned == (stored.id if read_conversation else None), (
                        user,
                        requested,
                        returned,
                    )
                assert outcomes == [refusal, refusal], (user, requested, outcomes)


@pytest.mark.parametrize(
    "level",
    [LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE],
    ids=["reader", "editor", "manager"],
)
def test_child_agent_mutation_capability_requires_effective_owner(
    perm_store: SqlAlchemyPermissionStore,
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    level: int,
) -> None:
    """An agent creator with inherited non-owner access cannot edit a child."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    parent = conv_store.create_conversation()
    child = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="summarizer",
    )
    perm_store.ensure_user(ALICE)
    perm_store.grant(ALICE, parent.id, level)

    assert not can_mutate_session_agent(
        ALICE,
        child.id,
        _session_agent(created_by=ALICE, session_id=parent.id),
        perm_store,
        conv_store,
        conversation=child,
    )


def test_child_agent_mutation_capability_inherits_owner(
    perm_store: SqlAlchemyPermissionStore,
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parent owner and agent creator may edit the child agent."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    parent = conv_store.create_conversation()
    child = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="summarizer",
    )
    perm_store.ensure_user(ALICE)
    perm_store.grant(ALICE, parent.id, LEVEL_OWNER)

    assert can_mutate_session_agent(
        ALICE,
        child.id,
        _session_agent(created_by=ALICE, session_id=parent.id),
        perm_store,
        conv_store,
        conversation=child,
    )


def test_agent_mutation_capability_preserves_auth_disabled_mode(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """The capability stays permissive when no ownership model is configured."""
    assert can_mutate_session_agent(
        None,
        "unresolved-session",
        _session_agent(created_by=None),
        None,
        conv_store,
    )


@pytest.mark.asyncio
async def test_permissions_disabled_returns_empty_access(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """With no permission store, the helper is a no-op (level None, no fetch)."""
    access = await require_access_and_level(
        None, "a42067bcc66e9b4bfaa3215131aefc96", LEVEL_READ, None, conv_store
    )

    assert access.level is None
    assert access.conversation is None


@pytest.mark.asyncio
async def test_unauthenticated_with_store_raises_401(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """An anonymous caller against an enabled store is rejected with 401."""
    conv = conv_store.create_conversation()

    with pytest.raises(OmnigentError) as exc:
        await require_access_and_level(None, conv.id, LEVEL_READ, perm_store, conv_store)

    assert exc.value.code == ErrorCode.UNAUTHORIZED


@pytest.mark.asyncio
async def test_missing_conversation_raises_404(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """A non-admin asking for a conversation that does not exist gets 404."""
    perm_store.ensure_user(ALICE)

    with pytest.raises(OmnigentError) as exc:
        await require_access_and_level(
            ALICE, "1d0b12236c77f69f5073a53583de1a3f", LEVEL_READ, perm_store, conv_store
        )

    assert exc.value.code == ErrorCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("permissions_enabled", [False, True])
async def test_provisional_session_never_reaches_stores(
    perm_store: SqlAlchemyPermissionStore,
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    combined: bool,
    permissions_enabled: bool,
) -> None:
    """Client-only route IDs must not reach stores with numeric session keys."""

    def unexpected_lookup(*args: object, **kwargs: object) -> None:
        pytest.fail("A provisional session reached a backing store")

    monkeypatch.setattr(perm_store, "resolve_access", unexpected_lookup)
    monkeypatch.setattr(conv_store, "get_conversation", unexpected_lookup)
    monkeypatch.setattr(_auth_helpers, "check_session_access", unexpected_lookup)
    check = require_access_and_level if combined else require_access
    with pytest.raises(OmnigentError) as exc:
        await check(
            ALICE,
            "temp:0123456789abcdef0123456789abcdef",
            LEVEL_READ,
            perm_store if permissions_enabled else None,
            conv_store,
        )
    assert exc.value.code == ErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_access_check_shares_a_single_pool_checkout(
    perm_store: SqlAlchemyPermissionStore, conv_store: SqlAlchemyConversationStore
) -> None:
    """The permission resolve + conversation + metadata reads share one checkout.

    On the per-streamed-event path this check re-runs for a session whose data
    is stable for the turn, so the pool checkout (plus ``pool_pre_ping``) is the
    cost that matters. The stores share one engine here, so the read burst must
    collapse to a single checkout rather than one per store call.
    """
    from sqlalchemy import event

    conv = conv_store.create_conversation()
    perm_store.ensure_user(ALICE)
    perm_store.grant(ALICE, conv.id, LEVEL_OWNER)

    engine = conv_store._engine
    checkouts: list[int] = []

    def _on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        checkouts.append(1)

    event.listen(engine, "checkout", _on_checkout)
    try:
        access = await require_access_and_level(ALICE, conv.id, LEVEL_READ, perm_store, conv_store)
    finally:
        event.remove(engine, "checkout", _on_checkout)

    assert access.conversation is not None and access.conversation.id == conv.id
    assert len(checkouts) == 1, (
        f"the access-control read burst must share one checkout, got {len(checkouts)}"
    )


# ── require_agent_owner ────────────────────────────────────────────────────────


def test_agent_owner_allows_creator(
    perm_store: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recorded creator may mutate their session-scoped agent."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    perm_store.ensure_user(ALICE)
    # No raise == allowed.
    require_agent_owner(ALICE, _session_agent(created_by=ALICE), perm_store)


def test_agent_owner_rejects_non_creator(
    perm_store: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A different user (e.g. a shared editor) is refused with 403."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    perm_store.ensure_user(BOB)
    with pytest.raises(OmnigentError) as exc:
        require_agent_owner(BOB, _session_agent(created_by=ALICE), perm_store)
    assert exc.value.code == ErrorCode.FORBIDDEN


def test_agent_owner_admin_bypass(
    perm_store: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace admin may mutate an agent they do not own."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    perm_store.ensure_user(BOB)
    perm_store.set_admin(BOB, True)
    require_agent_owner(BOB, _session_agent(created_by=ALICE), perm_store)


def test_agent_owner_disabled_auth_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no permission store (auth off), the check is a no-op."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    require_agent_owner(None, _session_agent(created_by=ALICE), None)


def test_agent_owner_single_user_allows(
    perm_store: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local single-user mode short-circuits to allow (no second identity)."""
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: True)
    require_agent_owner(None, _session_agent(created_by=None), perm_store)


def test_agent_owner_legacy_null_is_admin_only(
    perm_store: SqlAlchemyPermissionStore,
    conv_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy row (created_by=None) is admin-only — no session-owner fallback.

    The reverse lookup to an owning session is not dependable (reuse and session
    deletion), so an unowned agent can only be mutated by an admin; the original
    owner must re-upload to get a properly owned agent.
    """
    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)
    conv = conv_store.create_conversation()
    perm_store.ensure_user(ALICE)
    perm_store.grant(ALICE, conv.id, LEVEL_OWNER)

    agent = _session_agent(created_by=None, session_id=conv.id)
    # Even the owning session's owner is refused for a NULL row.
    with pytest.raises(OmnigentError) as exc:
        require_agent_owner(ALICE, agent, perm_store)
    assert exc.value.code == ErrorCode.FORBIDDEN

    # An admin may mutate it.
    perm_store.ensure_user(BOB)
    perm_store.set_admin(BOB, True)
    require_agent_owner(BOB, agent, perm_store)


def test_delegated_runner_credentials_allow_gateway_only():
    assert delegated_path_allowed("/v1/mcp/tracker")
    assert not delegated_path_allowed("/v1/mcp-registry/services/tracker/connection")


def test_delegated_credentials_reach_the_workflows_api():
    """An agent's workflow tools call /v1/workflows with the runner's credentials."""
    assert delegated_path_allowed("/v1/workflows")
    assert delegated_path_allowed("/v1/workflows/0123456789abcdef0123456789abcdef")
    assert not delegated_path_allowed("/v1/workflowsX")


def test_only_the_owner_grant_on_the_root_makes_the_session_owner(
    perm_store: SqlAlchemyPermissionStore,
    conv_store: SqlAlchemyConversationStore,
    subtests: Any,
) -> None:
    """No admin bypass and no grant short of owner; a sub-agent is its root's owner's."""
    root = conv_store.create_conversation()
    child = conv_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, sub_agent_name="helper"
    )
    grants = {
        "owner@example.com": (root.id, LEVEL_OWNER),
        "manager@example.com": (root.id, LEVEL_MANAGE),
        "editor@example.com": (root.id, LEVEL_EDIT),
        "viewer@example.com": (root.id, LEVEL_READ),
        "admin-owner@example.com": (root.id, LEVEL_OWNER),
        "admin-reader@example.com": (root.id, LEVEL_READ),
        "admin-child-owner@example.com": (child.id, LEVEL_OWNER),
    }
    for user, (session_id, level) in grants.items():
        perm_store.ensure_user(user)
        perm_store.grant(user, session_id, level)
    for admin in (
        "admin-owner@example.com",
        "admin-reader@example.com",
        "admin-child-owner@example.com",
        "admin-no-grant@example.com",
    ):
        perm_store.ensure_user(admin)
        perm_store.set_admin(admin, True)
    perm_store.grant(RESERVED_USER_PUBLIC, root.id, LEVEL_EDIT)
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    expected = {
        "owner@example.com": True,
        "admin-owner@example.com": True,
        "manager@example.com": False,
        "editor@example.com": False,
        "viewer@example.com": False,
        "admin-reader@example.com": False,
        "admin-no-grant@example.com": False,
        "admin-child-owner@example.com": False,
        "stranger@example.com": False,
        None: False,
    }
    for session in (root, child):
        for user, owner in expected.items():
            with subtests.test(user=user, session=session.kind):
                assert (
                    is_session_owner(
                        user, session, auth_provider=auth, permission_store=perm_store
                    )
                    is owner
                )
    with subtests.test(auth="off"):
        assert is_session_owner(None, child, auth_provider=None, permission_store=perm_store)
    with subtests.test(permissions="off"):
        assert is_session_owner(
            "viewer@example.com", child, auth_provider=auth, permission_store=None
        )


def _factory_filed_session(db_uri: str, conv_store: Any) -> tuple[Any, Any]:
    """A session filed in its owner's Factory-enabled project."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    project = SqlAlchemyProjectStore(db_uri).create(
        uuid.uuid4().hex, "Work", "owner@example.com", {"factory": {"enabled": True}}
    )
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project.id, actor_user_id="owner@example.com", changes={"enabled": True}
    )
    return project, conv_store.create_conversation(project_id=project.id)


def _factory_runtime(db_uri: str, *, owner_flag: bool) -> Any:
    """The deployment's Factory gate on, with every user's own flag *owner_flag*."""
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.project_store.access import DefaultProjectAccessProvider

    return FactoryRuntime(
        db_uri, enabled_for=lambda _: owner_flag, access_provider=DefaultProjectAccessProvider()
    )


def _allowed(helper: str, user: str, session_id: str, perm_store: Any, conv_store: Any) -> bool:
    from omnigent.server.permissions import check_session_access
    from omnigent.server.routes._auth_helpers import require_access_and_level_sync

    if helper == "check":
        return check_session_access(user, session_id, LEVEL_READ, perm_store, conv_store)
    try:
        require_access_and_level_sync(user, session_id, LEVEL_READ, perm_store, conv_store)
        return True
    except OmnigentError as error:
        assert error.code == ErrorCode.NOT_FOUND
        return False


@pytest.mark.parametrize("factory_on", [True, False], ids=["factory-on", "factory-off"])
@pytest.mark.parametrize("helper", ["check", "snapshot"])
@pytest.mark.parametrize("owner,extra_statements", [(True, 0), (False, 1)])
def test_factory_session_ignores_legacy_grants_with_one_project_read(
    db_uri: str,
    perm_store,
    conv_store,
    helper: str,
    owner: bool,
    extra_statements: int,
    factory_on: bool,
) -> None:
    """Factory on, a non-owner's grant costs one project read and is ignored. Factory off, the
    filed session's check keeps it and runs the unfiled SQL."""
    import contextlib
    from dataclasses import replace

    from omnigent.server.permissions import check_session_access
    from omnigent.server.routes._auth_helpers import require_access_and_level_sync
    from tests._helpers.statements import recorded_statements

    project, conv = _factory_filed_session(db_uri, conv_store)
    user = "owner@example.com" if owner else "guest@example.com"
    perm_store.ensure_user("owner@example.com")
    perm_store.grant("owner@example.com", conv.id, LEVEL_OWNER)
    perm_store.ensure_user(user)
    perm_store.grant(user, conv.id, LEVEL_OWNER if owner else LEVEL_MANAGE)

    from omnigent.server.session_sharing import factory_session_policy_scope

    runtime = _factory_runtime(db_uri, owner_flag=True)

    def allowed(row):
        with factory_session_policy_scope(runtime) if factory_on else contextlib.nullcontext():
            return allowed_in_scope(row)

    def allowed_in_scope(row):
        if helper == "check":
            return check_session_access(user, row.id, LEVEL_READ, perm_store, conv_store, row)
        try:
            require_access_and_level_sync(user, row.id, LEVEL_READ, perm_store, conv_store)
            return True
        except OmnigentError as error:
            assert error.code == ErrorCode.NOT_FOUND
            return False

    unfiled = replace(conv, project_id=None)
    if helper == "snapshot":
        conv_store.set_conversation_project(conv.id, None)
    assert allowed(unfiled)
    with recorded_statements(db_uri) as baseline:
        assert allowed(unfiled)
    if helper == "snapshot":
        conv_store.set_conversation_project(conv.id, project.id)
    with recorded_statements(db_uri) as restricted:
        assert allowed(conv) is (owner or not factory_on)
    if factory_on:
        assert len(restricted) - len(baseline) == extra_statements
    else:
        assert restricted == baseline
    assert perm_store.get_direct(user, conv.id) is not None


def test_factory_session_store_filter_dispatches_extension_result(db_uri: str, conv_store) -> None:
    from dataclasses import replace

    from omnigent.server.permissions import check_session_access
    from omnigent.server.routes._auth_helpers import require_access_and_level_sync

    class ExtensionPermissions(SqlAlchemyPermissionStore):
        def filter_session_access(self, user_id, conversation_id, access, **options):
            filtered = super().filter_session_access(user_id, conversation_id, access, **options)
            if user_id == "viewer@example.com":
                return replace(filtered, user_grant_level=LEVEL_READ)
            return filtered

    permissions = ExtensionPermissions(db_uri)
    _, conv = _factory_filed_session(db_uri, conv_store)
    viewer = "viewer@example.com"
    permissions.ensure_user(viewer)
    permissions.grant(viewer, conv.id, LEVEL_MANAGE)
    # This verifies extension dispatch, not a production folder-inheritance implementation.
    assert check_session_access(viewer, conv.id, LEVEL_READ, permissions, conv_store)
    assert not check_session_access(viewer, conv.id, LEVEL_EDIT, permissions, conv_store)
    access = require_access_and_level_sync(viewer, conv.id, LEVEL_READ, permissions, conv_store)
    assert access.level == LEVEL_READ


def test_a_store_whose_check_takes_no_keywords_serves_a_child(db_uri: str, conv_store) -> None:
    """With the gate on and every user's flag off, a child GET calls such a store as main does."""
    from omnigent.server.session_sharing import factory_session_policy_scope

    class PositionalPermissions(SqlAlchemyPermissionStore):
        def check_access(self, user_id, conversation_id, required_level):
            return super().check_access(user_id, conversation_id, required_level)

    permissions, root = PositionalPermissions(db_uri), conv_store.create_conversation()
    permissions.ensure_user(ALICE)
    permissions.grant(ALICE, root.id, LEVEL_READ)
    child = conv_store.create_conversation(parent_conversation_id=root.id)
    with factory_session_policy_scope(_factory_runtime(db_uri, owner_flag=False)):
        assert _allowed("snapshot", ALICE, child.id, permissions, conv_store)


@pytest.mark.parametrize("helper", ["check", "snapshot"])
@pytest.mark.parametrize("target", ["root", "child"])
def test_owner_flag_off_costs_main_statements_plus_one_project_select(
    db_uri: str, perm_store, conv_store, helper: str, target: str
) -> None:
    """Factory on for the deployment but off for the owner and the caller: a non-owner keeps
    their grant, and the check runs main's exact statements plus one project SELECT."""
    from omnigent.server.session_sharing import factory_session_policy_scope
    from tests._helpers.statements import recorded_statements

    project, root = _factory_filed_session(db_uri, conv_store)
    child = conv_store.create_conversation(parent_conversation_id=root.id)
    for user, level in (("owner@example.com", LEVEL_OWNER), ("guest@example.com", LEVEL_READ)):
        perm_store.ensure_user(user)
        for row in (root, child):
            perm_store.grant(user, row.id, level)
    session_id = root.id if target == "root" else child.id
    runtime = _factory_runtime(db_uri, owner_flag=False)

    def statements() -> list[str]:
        with factory_session_policy_scope(runtime):
            assert _allowed(helper, "guest@example.com", session_id, perm_store, conv_store)
            with recorded_statements(db_uri) as recorded:
                assert _allowed(helper, "guest@example.com", session_id, perm_store, conv_store)
        return recorded

    # Unfiled, the policy never runs, so these are main's statements.
    conv_store.set_conversation_project(root.id, None)
    main_statements = statements()
    conv_store.set_conversation_project(root.id, project.id)
    filed = statements()
    project_reads = [sql for sql in filed if "FROM projects" in sql]
    assert len(project_reads) == 1, filed
    assert [sql for sql in filed if sql not in project_reads] == main_statements


@pytest.mark.parametrize("caller", ["admin", "public"])
def test_factory_session_admin_needs_no_project_read_and_public_grants_count_for_nothing(
    db_uri: str, perm_store, conv_store, caller: str
) -> None:
    from omnigent.server.session_sharing import factory_session_policy_scope
    from tests._helpers.statements import recorded_statements

    _, conv = _factory_filed_session(db_uri, conv_store)
    perm_store.ensure_user("owner@example.com")
    perm_store.grant("owner@example.com", conv.id, LEVEL_OWNER)
    user = f"{caller}@example.com"
    perm_store.ensure_user(user)
    if caller == "admin":
        perm_store.set_admin(user, True)
    else:
        perm_store.grant(RESERVED_USER_PUBLIC, conv.id, LEVEL_READ)
    runtime = _factory_runtime(db_uri, owner_flag=True)
    for helper in ("check", "snapshot"):
        # With Factory off, both callers get in, as on main.
        assert _allowed(helper, user, conv.id, perm_store, conv_store)
        with factory_session_policy_scope(runtime), recorded_statements(db_uri) as recorded:
            allowed = _allowed(helper, user, conv.id, perm_store, conv_store)
        assert allowed is (caller == "admin"), helper
        project_reads = sum("FROM projects" in sql for sql in recorded)
        assert project_reads == (0 if caller == "admin" else 1), (helper, recorded)
