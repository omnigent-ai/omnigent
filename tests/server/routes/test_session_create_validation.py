"""Tests for the shared session-create validation helper.

Focused on :func:`validate_session_agent`'s owning-session authorization for
session-scoped agents. The interactive ``POST /v1/sessions`` route and the
scheduled-task create/fire paths all funnel through here, so a single-user
server (which persists the local owner as ``None``) must authorize a
session-scoped agent the same way the interactive route does with the ``local``
sentinel — rather than tripping the ``require_access`` unauthenticated guard.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from omnigent.db.utils import generate_agent_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.routes._session_create_validation import (
    permission_mode_skips_approval,
    validate_session_agent,
)
from omnigent.spec import ExtractionError
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from tests._helpers.session import bundle_files
from tests._helpers.statements import recorded_statements


@pytest.fixture()
def agent_store(db_uri: str) -> SqlAlchemyAgentStore:
    return SqlAlchemyAgentStore(db_uri)


@pytest.fixture()
def conv_store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture()
def perm_store(db_uri: str) -> SqlAlchemyPermissionStore:
    return SqlAlchemyPermissionStore(db_uri)


def _mint_session_agent(
    conv_store: SqlAlchemyConversationStore,
    *,
    agent_id: str = "a0000000000000000000000000000010",
) -> str:
    """Mint a session-scoped agent and return its id."""
    created = conv_store.create_session_with_agent(
        agent_id=agent_id,
        agent_name="claude-native-ui (fork ag_x)",
        agent_bundle_location="ag_x/bundle",
        agent_description=None,
        title="session-scoped claude",
    )
    return created.agent.id


@pytest.mark.asyncio
async def test_single_user_none_authorizes_session_scoped_agent(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-user ``None`` owner reaches a ``local``-owned session's agent.

    The scheduled-task path persists the local owner as ``None``; grants are
    keyed by the ``local`` sentinel. On a single-user server that ``None`` must
    resolve to ``local`` so the owning-session check passes, instead of the
    old 401.
    """
    monkeypatch.setattr(
        "omnigent.server.routes._session_create_validation.local_single_user_enabled",
        lambda: True,
    )
    agent_id = _mint_session_agent(conv_store)
    # The mint's spawn-tree root is owned by the local sentinel, exactly as a
    # single-user server records it.
    agent = agent_store.get(agent_id)
    assert agent is not None and agent.session_id is not None
    perm_store.ensure_user(RESERVED_USER_LOCAL)
    perm_store.grant(RESERVED_USER_LOCAL, agent.session_id, 4)

    result = await validate_session_agent(
        user_id=None,
        agent_id=agent_id,
        agent_store=agent_store,
        permission_store=perm_store,
        conversation_store=conv_store,
    )
    assert result.id == agent_id


@pytest.mark.asyncio
async def test_multi_user_none_still_unauthorized_for_session_scoped_agent(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A multi-user server keeps 401ing an unauthenticated session-scoped bind.

    Off the single-user path, ``None`` means "no identity" and the fail-closed
    guard must still reject — the local fallback must not leak into multi-user.
    """
    monkeypatch.setattr(
        "omnigent.server.routes._session_create_validation.local_single_user_enabled",
        lambda: False,
    )
    agent_id = _mint_session_agent(conv_store)

    with pytest.raises(OmnigentError) as excinfo:
        await validate_session_agent(
            user_id=None,
            agent_id=agent_id,
            agent_store=agent_store,
            permission_store=perm_store,
            conversation_store=conv_store,
        )
    assert excinfo.value.code == ErrorCode.UNAUTHORIZED


@pytest.mark.asyncio
async def test_template_agent_skips_owning_session_check(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
) -> None:
    """A template agent (no owning session) needs no access check.

    This is the ``builtin``/template path a correctly-seeded harness resolves
    to; it authorizes regardless of ``user_id``.
    """
    created = agent_store.create(
        "a0000000000000000000000000000011",
        "claude-native-ui",
        "ag_tmpl/bundle",
    )
    assert created.session_id is None

    result = await validate_session_agent(
        user_id=None,
        agent_id=created.id,
        agent_store=agent_store,
        permission_store=perm_store,
        conversation_store=conv_store,
    )
    assert result.id == created.id


def _owners_session_and_fork(conv_store: SqlAlchemyConversationStore) -> tuple[str, str, str]:
    """Alice's session and its fork, sharing one agent row; returns (agent, S, F)."""
    created = conv_store.create_session_with_agent(
        agent_id="a0000000000000000000000000000020",
        agent_name="orion",
        agent_bundle_location="a0000000000000000000000000000020/bundle",
        agent_description=None,
        title="alice's session",
        created_by="alice@example.com",
    )
    fork = conv_store.fork_conversation(created.conversation.id, agent_id=created.agent.id)
    return created.agent.id, created.conversation.id, fork.id


@pytest.mark.asyncio
async def test_edit_on_any_session_sharing_an_agent_authorizes_it(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
) -> None:
    """Bob can edit only the fork; the reverse lookup may pick the other root."""
    agent_id, source_id, fork_id = _owners_session_and_fork(conv_store)
    perm_store.ensure_user("bob@example.com")
    perm_store.grant("bob@example.com", fork_id, LEVEL_EDIT)
    # Worst case for Bob: the lookup returns the session he cannot edit.
    agent_store._session_id_for_agent = lambda _agent_id: source_id  # type: ignore[method-assign]

    result = await validate_session_agent(
        user_id="bob@example.com",
        agent_id=agent_id,
        agent_store=agent_store,
        permission_store=perm_store,
        conversation_store=conv_store,
    )
    assert result.id == agent_id

    perm_store.ensure_user("carol@example.com")
    with pytest.raises(OmnigentError) as excinfo:
        await validate_session_agent(
            user_id="carol@example.com",
            agent_id=agent_id,
            agent_store=agent_store,
            permission_store=perm_store,
            conversation_store=conv_store,
        )
    assert excinfo.value.code in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND)


@pytest.mark.asyncio
async def test_read_on_sessions_sharing_an_agent_does_not_authorize_it(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
) -> None:
    """READ on the owning session or a fork is not enough to bind the shared agent."""
    agent_id, source_id, fork_id = _owners_session_and_fork(conv_store)
    perm_store.ensure_user("bob@example.com")
    perm_store.grant("bob@example.com", source_id, LEVEL_READ)
    perm_store.grant("bob@example.com", fork_id, LEVEL_READ)

    with pytest.raises(OmnigentError) as excinfo:
        await validate_session_agent(
            user_id="bob@example.com",
            agent_id=agent_id,
            agent_store=agent_store,
            permission_store=perm_store,
            conversation_store=conv_store,
        )
    assert excinfo.value.code in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND)


@pytest.mark.asyncio
async def test_an_agents_owner_can_always_use_it(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
) -> None:
    """No session grant needed: the owner check runs before the session lookup."""
    agent_id, _source_id, _fork_id = _owners_session_and_fork(conv_store)
    perm_store.ensure_user("alice@example.com")

    result = await validate_session_agent(
        user_id="alice@example.com",
        agent_id=agent_id,
        agent_store=agent_store,
        permission_store=perm_store,
        conversation_store=conv_store,
    )
    assert result.id == agent_id


@pytest.mark.parametrize(
    ("damage", "options", "expected_status"),
    [
        pytest.param("invalid-spec", {}, 400, id="invalid-spec"),
        pytest.param("corrupt-archive", {}, None, id="corrupt-archive"),
        pytest.param("invalid-key", {}, 201, id="invalid-key"),
        pytest.param(
            "invalid-key", {"model_override": "test-model"}, 400, id="invalid-key-model-override"
        ),
    ],
)
async def test_hostless_create_rejects_an_owners_invalid_bundle(
    auth_client: httpx.AsyncClient,
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    db_uri: str,
    tmp_path: Path,
    damage: str,
    options: dict[str, str],
    expected_status: int | None,
) -> None:
    owner = "alice@example.com"
    agent_id = generate_agent_id()
    if damage == "invalid-key":
        location = "../bad"
    else:
        location = f"{agent_id}/bundle"
        bundle = (
            bundle_files({"config.yaml": b"name: broken\n"})
            if damage == "invalid-spec"
            else b"not a tarball"
        )
        LocalArtifactStore(str(tmp_path / "artifacts")).put(location, bundle)
    agent_store.create_user_agent(agent_id, "broken", location, owner=owner)

    create = auth_client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, **options},
        headers={"X-Forwarded-Email": owner},
    )
    with recorded_statements(db_uri) as statements:
        if damage == "corrupt-archive":
            with pytest.raises(ExtractionError, match="invalid tarball"):
                await create
        else:
            response = await create
            assert response.status_code == expected_status, response.text
            if expected_status == 201:
                return
            if damage == "invalid-spec":
                assert "spec_version" in response.text
            else:
                assert "Cannot load the agent to validate" in response.text
    # A later snapshot failure can undo an insert, hiding a late rejection.
    assert not any("INSERT INTO conversations " in statement for statement in statements)
    assert not conv_store.list_conversations(limit=1, include_archived=True).data


def test_session_roots_for_an_agent_are_distinct_and_bounded(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    agent_id, source_id, fork_id = _owners_session_and_fork(conv_store)
    conv_store.create_conversation(
        agent_id=agent_id, parent_conversation_id=source_id, kind="sub_agent", title="child"
    )

    assert sorted(conv_store.list_session_roots_for_agent(agent_id, 50)) == sorted(
        [source_id, fork_id]
    )
    assert len(conv_store.list_session_roots_for_agent(agent_id, 1)) == 1


def test_many_children_of_one_session_never_crowd_out_another_root(
    conv_store: SqlAlchemyConversationStore,
) -> None:
    """A source session's children all share its root, so they must not use up the
    limit and hide the fork a reader may have been shared. More rows than one page."""
    agent_id, source_id, fork_id = _owners_session_and_fork(conv_store)
    for i in range(250):
        conv_store.create_conversation(
            agent_id=agent_id, parent_conversation_id=source_id, kind="sub_agent", title=f"c{i}"
        )

    for limit in (2, 50):
        assert sorted(conv_store.list_session_roots_for_agent(agent_id, limit)) == sorted(
            [source_id, fork_id]
        )


@pytest.mark.asyncio
async def test_sandbox_preview_authorizes_a_shared_agent_like_binding(
    agent_store: SqlAlchemyAgentStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
) -> None:
    """The model-options preview accepts EDIT on any session sharing the agent,
    exactly as session binding does, instead of 404ing on the lookup's root."""
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.sandbox_inference import create_sandbox_inference_router

    agent_id, source_id, fork_id = _owners_session_and_fork(conv_store)
    perm_store.ensure_user("bob@example.com")
    perm_store.grant("bob@example.com", fork_id, LEVEL_EDIT)
    agent_store._session_id_for_agent = lambda _agent_id: source_id  # type: ignore[method-assign]
    spec = SimpleNamespace(
        executor=SimpleNamespace(
            config={"harness": "claude-sdk"}, type="omnigent", auth=None, profile=None
        )
    )
    cache = SimpleNamespace(load=lambda *_args, **_kwargs: SimpleNamespace(spec=spec))
    catalog = {"configured": True, "models": ["m"]}

    class _Service:
        async def prepare(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            return {"catalog": catalog}

    app = FastAPI()
    app.state.inference_catalog = _Service()

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": exc.message})

    app.include_router(
        create_sandbox_inference_router(
            agent_store=agent_store,
            agent_cache=cache,
            conversation_store=conv_store,
            permission_store=perm_store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    url = f"/v1/sandbox-providers/p/harnesses/claude-sdk/model-options?agent_id={agent_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        bob = await client.get(url, headers={"X-Forwarded-Email": "bob@example.com"})
        carol = await client.get(url, headers={"X-Forwarded-Email": "carol@example.com"})
        unknown = await client.get(
            url.replace(agent_id, "f" * 32), headers={"X-Forwarded-Email": "bob@example.com"}
        )

    assert bob.status_code == 200, bob.text
    assert bob.json() == catalog
    assert carol.status_code == 404, carol.text
    # Clients read the missing-agent reason from ``detail``.
    assert unknown.status_code == 404, unknown.text
    assert unknown.json() == {"detail": "Agent not found"}


# Approval classification follows each launcher's exact-value and whitespace contract.
@pytest.mark.parametrize(
    ("harness", "mode", "skips"),
    [
        ("claude-sdk", "bypassPermissions", True),
        ("claude-native", "dontAsk", True),
        ("codex-native", "full-access", True),
        ("codex-native", "bypass", True),
        ("cursor-native", "yolo", True),
        ("antigravity-native", "skip", True),
        ("devin-native", "dangerous", True),
        ("cursor", "auto", True),
        ("cursor", "AUTO", False),
        ("cursor", "", True),
        ("genie", "", True),
        ("claude-sdk", "", False),
        ("acp:example", "", False),
        ("cursor", "\u2003auto\u00a0", True),
        ("genie", "\u2003ask-for-approval\u00a0", False),
        ("acp:example", "\u2003default\u00a0", False),
        ("claude-native", "\u2003default\u00a0", True),
        ("cursor", None, True),
        ("cursor", " auto ", True),
        ("cursor", "   ", True),
        ("cursor", " bypassPermissions ", True),
        ("cursor", " default ", False),
        ("cursor", " ask ", False),
        ("claude-sdk", "auto", False),
        ("claude-sdk", " auto ", True),
        ("claude-sdk", " default ", True),
        ("claude-sdk", "   ", True),
        ("claude-native", " default ", True),
        ("codex-native", " read-only ", True),
        ("genie", " full-access ", True),
        ("genie", "   ", True),
        ("genie", " ask-for-approval ", False),
        ("acp:example", " bypassPermissions ", True),
        ("acp:example", " default ", False),
        ("acp:example", "   ", False),
        ("grok", " default ", False),
        ("opencode-native", " default ", True),
        (None, " default ", True),
    ],
)
def test_permission_modes_follow_launch_normalization(
    harness: str | None, mode: str | None, skips: bool
) -> None:
    """Approval checks follow whitespace defaults without relaxing exact-value launchers."""
    assert permission_mode_skips_approval(mode, harness=harness) is skips
