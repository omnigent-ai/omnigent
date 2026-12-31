"""Tests for the per-server session-sharing mode gate.

Covers the whole feature surface:

- :meth:`SharingMode.coerce` — the fail-open-to-ON contract for the
  env-var and callable boundaries.
- ``create_app(sharing_mode=…)`` wiring — static value, per-request
  callable, and the ``OMNIGENT_SHARING_MODE`` env-var default.
- ``GET /v1/info`` reporting ``sharing_mode`` so the web app stays in
  lockstep with the server gate.
- The ``PUT /v1/sessions/{id}/permissions`` gate: ``OFF`` rejects all
  new grants (403), ``READ_ONLY`` caps grants at read (edit → 403,
  read → ok), and ``ON`` is behavior-preserving. Revoke stays allowed
  in every mode.

The app is built via the real :func:`create_app` so the tests exercise
the actual ``app.state.sharing_mode`` normalization and the route gate,
not a hand-rolled stub. Requests go through ``httpx.ASGITransport`` (no
lifespan) since none of these paths need the runtime.
"""

from __future__ import annotations

import errno
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import sharing_settings
from omnigent.server.app import create_app
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    AuthProvider,
    SharingMode,
    UnifiedAuthProvider,
    workspace_sharing_blocked,
)
from omnigent.server.client_capabilities import PERMISSION_LEVELS_HEADER
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.sharing_settings import (
    SiblingSessionDestinations,
    read_public_sharing_override,
    read_sharing_mode_override,
    read_sibling_session_destinations_override,
    resolve_sharing_mode_path,
    write_public_sharing_override,
    write_sharing_mode_override,
    write_sibling_session_destinations_override,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

# Reserved test identities. The owner is granted MANAGE so it can reach
# the grant endpoint; the grantee is the target of each new grant; the admin
# manages the server-wide sharing mode.
_OWNER = "owner@sharing.test"
_GRANTEE = "bob@sharing.test"
_ADMIN = "admin@sharing.test"


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``resolve_data_dir()`` at the per-test tmp dir so the file-backed
    sharing overrides are isolated, and reset the module cache so no value
    leaks across tests."""
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "")
    monkeypatch.delenv("OMNIGENT_PUBLIC_SHARING_MAX_LEVEL", raising=False)
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    sharing_settings._cache = {}


def _build_app(
    db_uri: str,
    tmp_path: Path,
    *,
    sharing_mode: SharingMode | object | None = None,
    public_sharing: bool | object | None = None,
    public_sharing_max_level: str | None = None,
    default_public_sessions: str | None = None,
    permission_store: SqlAlchemyPermissionStore | None = None,
    auth_provider: AuthProvider | None = None,
    comment_sharing: bool | Callable[[], bool] | None = None,
    feature_flags: FeatureFlags | None = None,
    session_leave: bool | Callable[[], bool] = True,
    peer_session_messaging: bool | Callable[[], bool] | None = None,
    sibling_session_destinations: str | Callable[[], str] | None = None,
) -> FastAPI:
    """Build a real ``create_app`` wired to per-test SQLite stores."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=permission_store,
        auth_provider=auth_provider,
        sharing_mode=sharing_mode,
        public_sharing=public_sharing,
        public_sharing_max_level=public_sharing_max_level,
        default_public_sessions=default_public_sessions,
        comment_sharing=comment_sharing,
        feature_flags=feature_flags,
        session_leave=session_leave,
        peer_session_messaging=peer_session_messaging,
        sibling_session_destinations=sibling_session_destinations,
    )


def _client(app: FastAPI, email: str | None = None) -> httpx.AsyncClient:
    """An in-process async client, optionally carrying a header identity."""
    headers = {"X-Forwarded-Email": email} if email else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=headers,
    )


def _seed_owned_session(
    db_uri: str,
    tmp_path: Path,
    *,
    sharing_mode: SharingMode = SharingMode.ON,
    public_sharing: bool | object | None = None,
    workspace: str | None = None,
    public_sharing_max_level: str | None = None,
    comment_sharing: bool | None = None,
    feature_flags: FeatureFlags | None = None,
) -> tuple[FastAPI, str]:
    """Build an app whose ``_OWNER`` identity manages a real session.

    Seeds a conversation and an OWNER grant directly into the shared DB
    so ``PUT …/permissions`` gets past the manage-access check and hits
    the sharing gate (and, when allowed, actually persists the grant).
    ``workspace`` sets the session's recorded cwd, exercising the
    ``RESTRICTED_READ_ONLY`` home/root block; ``public_sharing`` exercises
    the public-access gate.
    """
    permission_store = SqlAlchemyPermissionStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    conv = conversation_store.create_conversation(workspace=workspace)
    permission_store.ensure_user(_OWNER)
    permission_store.grant(_OWNER, conv.id, LEVEL_OWNER)
    app = _build_app(
        db_uri,
        tmp_path,
        sharing_mode=sharing_mode,
        public_sharing=public_sharing,
        public_sharing_max_level=public_sharing_max_level,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        comment_sharing=comment_sharing,
        feature_flags=feature_flags,
    )
    return app, conv.id


@pytest.mark.asyncio
async def test_public_permission_ceiling_defaults_to_read(db_uri: str, tmp_path: Path) -> None:
    app, session_id = _seed_owned_session(db_uri, tmp_path)
    async with _client(app, _OWNER) as owner:
        info = (await owner.get("/v1/info")).json()
        assert info["public_sharing_max_level"] == "read"
        response = await owner.put(
            f"/v1/sessions/{session_id}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_EDIT},
        )
        assert response.status_code == 400


@pytest.mark.asyncio
async def test_public_edit_grant_obeys_live_ceiling_and_authentication(
    db_uri: str, tmp_path: Path, runtime_init: None
) -> None:
    from tests.server.helpers import create_test_agent

    app, session_id = _seed_owned_session(db_uri, tmp_path)
    async with _client(app, _OWNER) as bootstrap:
        created = await create_test_agent(bootstrap, user=_OWNER)
        session_id = created["_session_id"]
    store = SqlAlchemyPermissionStore(db_uri)
    store.ensure_user(_ADMIN, is_admin=True)
    store.ensure_user(_GRANTEE)
    store.grant(_GRANTEE, session_id, LEVEL_READ)
    async with (
        _client(app, _ADMIN) as admin,
        _client(app, _OWNER) as owner,
        _client(app, _GRANTEE) as member,
        _client(app) as anonymous,
    ):
        permissions_url = f"/v1/sessions/{session_id}/permissions"
        read_grant = await owner.put(
            permissions_url, json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_READ}
        )
        assert read_grant.status_code == 200
        enabled = await admin.put("/v1/sharing", json={"public_sharing_max_level": "edit"})
        assert enabled.status_code == 200
        assert enabled.json()["public_sharing_max_level"] == "edit"
        assert (await member.get(f"/v1/sessions/{session_id}")).json()["permission_level"] == 1
        edit_grant = await owner.put(
            permissions_url, json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_EDIT}
        )
        assert edit_grant.status_code == 200
        assert (await member.get(f"/v1/sessions/{session_id}")).json()["permission_level"] == 2
        assert (await anonymous.get(f"/v1/sessions/{session_id}")).status_code == 401
        assert (
            await member.put(
                permissions_url, json={"user_id": "third@sharing.test", "level": LEVEL_READ}
            )
        ).status_code == 403
        for level in (LEVEL_MANAGE, LEVEL_OWNER):
            assert (
                await owner.put(
                    permissions_url, json={"user_id": RESERVED_USER_PUBLIC, "level": level}
                )
            ).status_code == (400 if level == LEVEL_MANAGE else 422)
        assert (
            await member.post(
                f"/v1/sessions/{session_id}/agent-title", json={"title": "Shared session"}
            )
        ).status_code == 200
        lowered = await admin.put("/v1/sharing", json={"public_sharing_max_level": "read"})
        assert lowered.status_code == 200
        # The snapshot's raw grant cache is already warm; the cap must still apply.
        assert (await member.get(f"/v1/sessions/{session_id}")).json()["permission_level"] == 1
        assert (
            await member.post(
                f"/v1/sessions/{session_id}/agent-title", json={"title": "Denied rename"}
            )
        ).status_code == 403
        assert store.get(RESERVED_USER_PUBLIC, session_id).level == LEVEL_EDIT
        assert (await owner.get(f"/v1/sessions/{session_id}")).json()["permission_level"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [SharingMode.READ_ONLY, SharingMode.OFF])
async def test_public_edit_ceiling_cannot_bypass_sharing_mode(
    db_uri: str, tmp_path: Path, mode: SharingMode
) -> None:
    app, session_id = _seed_owned_session(
        db_uri, tmp_path, sharing_mode=mode, public_sharing_max_level="edit"
    )
    async with _client(app, _OWNER) as owner:
        response = await owner.put(
            f"/v1/sessions/{session_id}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_EDIT},
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_public_ceiling_requires_auth_and_validates_before_writes(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _build_app(db_uri, tmp_path)
    async with _client(app) as client:
        for invalid in ("edit", "manage", ""):
            response = await client.put(
                "/v1/sharing",
                json={"public_sharing": False, "public_sharing_max_level": invalid},
            )
            assert response.status_code in (400, 403)
            assert (await client.get("/v1/sharing")).json()["public_sharing_enabled"] is True
        assert (await client.get("/v1/sharing")).json()["public_sharing_max_level_options"] == [
            "read"
        ]
    monkeypatch.setenv("OMNIGENT_PUBLIC_SHARING_MAX_LEVEL", "edit")
    app = _build_app(db_uri, tmp_path)
    async with _client(app) as client:
        assert (await client.get("/v1/info")).json()["public_sharing_max_level"] == "read"


@pytest.mark.asyncio
async def test_deployment_managed_public_ceiling_is_not_writable(
    db_uri: str, tmp_path: Path
) -> None:
    store = SqlAlchemyPermissionStore(db_uri)
    store.ensure_user(_ADMIN, is_admin=True)
    app = _build_app(
        db_uri,
        tmp_path,
        auth_provider=UnifiedAuthProvider(source="header"),
        permission_store=store,
        public_sharing_max_level="edit",
    )
    async with _client(app, _ADMIN) as admin:
        state = (await admin.get("/v1/sharing")).json()
        assert state["public_sharing_max_level"] == "edit"
        assert state["public_sharing_max_level_editable"] is False
        assert (
            await admin.put("/v1/sharing", json={"public_sharing_max_level": "read"})
        ).status_code == 403


@pytest.mark.asyncio
async def test_explicit_local_identity_provider_cannot_enable_public_edit(
    db_uri: str, tmp_path: Path
) -> None:
    store = SqlAlchemyPermissionStore(db_uri)
    store.ensure_user(_ADMIN, is_admin=True)
    app = _build_app(
        db_uri,
        tmp_path,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=True),
        permission_store=store,
    )
    async with _client(app, _ADMIN) as admin:
        assert (
            await admin.put("/v1/sharing", json={"public_sharing_max_level": "edit"})
        ).status_code == 403
        assert (await admin.get("/v1/info")).json()["public_sharing_max_level"] == "read"


@pytest.mark.asyncio
async def test_invalid_public_ceiling_override_fails_closed(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_PUBLIC_SHARING_MAX_LEVEL", "edit")
    app, _ = _seed_owned_session(db_uri, tmp_path)
    path = sharing_settings.resolve_data_dir() / "public_sharing_max_level"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("manage\n")
    async with _client(app, _OWNER) as owner:
        assert (await owner.get("/v1/info")).json()["public_sharing_max_level"] == "read"


def _admin_app(
    db_uri: str,
    tmp_path: Path,
    *,
    sharing_mode: SharingMode | object | None = None,
    public_sharing: bool | object | None = None,
    public_sharing_max_level: str | None = None,
    default_public_sessions: str | None = None,
    peer_session_messaging: bool | Callable[[], bool] | None = None,
    sibling_session_destinations: str | Callable[[], str] | None = None,
) -> FastAPI:
    """Build an app with a seeded admin identity for the sharing routes.

    A ``None`` setting yields the editable file-backed default; a static value
    yields the non-editable (managed) case.
    """
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.ensure_user(_ADMIN, is_admin=True)
    return _build_app(
        db_uri,
        tmp_path,
        sharing_mode=sharing_mode,
        public_sharing=public_sharing,
        public_sharing_max_level=public_sharing_max_level,
        default_public_sessions=default_public_sessions,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        peer_session_messaging=peer_session_messaging,
        sibling_session_destinations=sibling_session_destinations,
    )


# ── SharingMode.coerce — fail-open-to-ON contract ────────────────────


@pytest.mark.parametrize(
    "value,expected",
    [
        (SharingMode.OFF, SharingMode.OFF),
        (SharingMode.READ_ONLY, SharingMode.READ_ONLY),
        (SharingMode.RESTRICTED_READ_ONLY, SharingMode.RESTRICTED_READ_ONLY),
        (SharingMode.ON, SharingMode.ON),
        ("off", SharingMode.OFF),
        ("read_only", SharingMode.READ_ONLY),
        ("restricted_read_only", SharingMode.RESTRICTED_READ_ONLY),
        ("on", SharingMode.ON),
        ("READ_ONLY", SharingMode.READ_ONLY),  # case-insensitive
        ("  Restricted_Read_Only  ", SharingMode.RESTRICTED_READ_ONLY),
        (" On ", SharingMode.ON),  # whitespace-tolerant
        (None, SharingMode.ON),  # unset → fail open
        ("", SharingMode.ON),  # empty → fail open
        ("garbage", SharingMode.ON),  # unrecognized → fail open
        (123, SharingMode.ON),  # wrong type → fail open
    ],
)
def test_coerce_fails_open_to_on(value: object, expected: SharingMode) -> None:
    """Anything unset/unrecognized coerces to ON; valid values round-trip."""
    assert SharingMode.coerce(value) is expected


# ── create_app wiring: env default / static / callable ───────────────


def test_wiring_defaults_to_on_when_env_unset(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No arg + unset env → the top-level default is ON."""
    monkeypatch.delenv("OMNIGENT_SHARING_MODE", raising=False)
    app = _build_app(db_uri, tmp_path)
    assert app.state.sharing_mode() is SharingMode.ON


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("off", SharingMode.OFF),
        ("read_only", SharingMode.READ_ONLY),
        ("on", SharingMode.ON),
        ("nonsense", SharingMode.ON),  # fail open
    ],
)
def test_wiring_reads_env_var(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    expected: SharingMode,
) -> None:
    """``OMNIGENT_SHARING_MODE`` is the top-level control when no arg is given."""
    monkeypatch.setenv("OMNIGENT_SHARING_MODE", raw)
    app = _build_app(db_uri, tmp_path)
    assert app.state.sharing_mode() is expected


def test_wiring_static_value_overrides_env(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit ``sharing_mode=`` beats the env var."""
    monkeypatch.setenv("OMNIGENT_SHARING_MODE", "off")
    app = _build_app(db_uri, tmp_path, sharing_mode=SharingMode.READ_ONLY)
    assert app.state.sharing_mode() is SharingMode.READ_ONLY


def test_wiring_callable_is_resolved_per_request(db_uri: str, tmp_path: Path) -> None:
    """A callable is invoked (and coerced) on each resolution, not cached."""
    modes = iter(["on", "off", "garbage"])
    app = _build_app(db_uri, tmp_path, sharing_mode=lambda: next(modes))
    assert app.state.sharing_mode() is SharingMode.ON
    assert app.state.sharing_mode() is SharingMode.OFF
    # The callable boundary also fails open for a bad value.
    assert app.state.sharing_mode() is SharingMode.ON


# ── GET /v1/info reports the mode ────────────────────────────────────


async def test_info_reports_default_on(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_SHARING_MODE", raising=False)
    app = _build_app(db_uri, tmp_path)
    async with _client(app) as c:
        resp = await c.get("/v1/info")
        assert resp.status_code == 200
        assert resp.json()["sharing_mode"] == "on"


@pytest.mark.parametrize(
    "mode,expected",
    [
        (SharingMode.OFF, "off"),
        (SharingMode.READ_ONLY, "read_only"),
        (SharingMode.RESTRICTED_READ_ONLY, "restricted_read_only"),
        (SharingMode.ON, "on"),
    ],
)
async def test_info_reports_configured_mode(
    db_uri: str, tmp_path: Path, mode: SharingMode, expected: str
) -> None:
    app = _build_app(db_uri, tmp_path, sharing_mode=mode)
    async with _client(app) as c:
        resp = await c.get("/v1/info")
        assert resp.json()["sharing_mode"] == expected


# ── The grant gate — no permission store needed (gate precedes it) ───


async def test_off_rejects_new_grant_at_any_level(db_uri: str, tmp_path: Path) -> None:
    """OFF blocks a new grant regardless of level, before the store check."""
    app = _build_app(db_uri, tmp_path, sharing_mode=SharingMode.OFF)
    async with _client(app) as c:
        for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
            resp = await c.put(
                "/v1/sessions/conv_absent/permissions",
                json={"user_id": _GRANTEE, "level": level},
            )
            assert resp.status_code == 403, resp.text
            assert "disabled" in resp.text.lower()


async def test_read_only_rejects_edit_grant(db_uri: str, tmp_path: Path) -> None:
    """READ_ONLY rejects an edit (level > read) grant with 403."""
    app = _build_app(db_uri, tmp_path, sharing_mode=SharingMode.READ_ONLY)
    async with _client(app) as c:
        resp = await c.put(
            "/v1/sessions/conv_absent/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_EDIT},
        )
        assert resp.status_code == 403, resp.text
        assert "read-only" in resp.text.lower()


# ── The grant gate — allowed paths persist against a real store ──────


async def test_on_allows_edit_grant(db_uri: str, tmp_path: Path) -> None:
    """ON is behavior-preserving: an edit grant succeeds (200)."""
    app, sid = _seed_owned_session(db_uri, tmp_path, sharing_mode=SharingMode.ON)
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_EDIT},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["level"] == LEVEL_EDIT


async def test_read_only_allows_read_but_not_edit(db_uri: str, tmp_path: Path) -> None:
    """READ_ONLY lets a read grant through but still rejects edit."""
    app, sid = _seed_owned_session(db_uri, tmp_path, sharing_mode=SharingMode.READ_ONLY)
    async with _client(app, _OWNER) as c:
        ok = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_READ},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["level"] == LEVEL_READ

        denied = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_EDIT},
        )
        assert denied.status_code == 403, denied.text


async def test_off_rejects_grant_even_with_manage_access(db_uri: str, tmp_path: Path) -> None:
    """Even a legitimate manager cannot create a grant when sharing is OFF."""
    app, sid = _seed_owned_session(db_uri, tmp_path, sharing_mode=SharingMode.OFF)
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_READ},
        )
        assert resp.status_code == 403, resp.text


async def test_revoke_is_unaffected_by_read_only(db_uri: str, tmp_path: Path) -> None:
    """Revoke stays allowed in READ_ONLY — only *new* grants are gated."""
    app, sid = _seed_owned_session(db_uri, tmp_path, sharing_mode=SharingMode.READ_ONLY)
    async with _client(app, _OWNER) as c:
        await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_READ},
        )
        revoke = await c.delete(f"/v1/sessions/{sid}/permissions/{_GRANTEE}")
        assert revoke.status_code == 204, revoke.text


# ── Gate order: the sharing mode is checked before the public checks ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,public_sharing,level,expected_message",
    [
        # Read-only cap (403) wins over the public ceiling (400) for an edit grant.
        (
            SharingMode.READ_ONLY,
            True,
            LEVEL_EDIT,
            "Sharing is limited to read-only access on this Omnigent server.",
        ),
        # The OFF refusal (403) wins over the public kill switch (403).
        (
            SharingMode.OFF,
            False,
            LEVEL_READ,
            "Sharing has been disabled for this Omnigent server.",
        ),
    ],
)
async def test_sharing_mode_refusal_precedes_public_checks(
    db_uri: str,
    tmp_path: Path,
    mode: SharingMode,
    public_sharing: bool,
    level: int,
    expected_message: str,
) -> None:
    """A public grant refused by the sharing mode reports the mode's message and status."""
    app, sid = _seed_owned_session(
        db_uri,
        tmp_path,
        sharing_mode=mode,
        public_sharing=public_sharing,
        public_sharing_max_level="read",
    )
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": level},
        )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["message"] == expected_message


async def test_access_check_precedes_sharing_gate(db_uri: str, tmp_path: Path) -> None:
    """A caller with no access to a missing session gets 404 even when sharing is OFF."""
    app, _ = _seed_owned_session(db_uri, tmp_path, sharing_mode=SharingMode.OFF)
    async with _client(app, _GRANTEE) as c:
        resp = await c.put(
            f"/v1/sessions/{uuid.uuid4().hex}/permissions",
            json={"user_id": "carol@sharing.test", "level": LEVEL_READ},
        )
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["message"] == "Conversation not found"


# ── workspace_sharing_blocked — the home/root cwd predicate ──────────


@pytest.mark.parametrize(
    "workspace",
    [
        "/",
        "/root",
        "/root/",  # trailing slash normalized
        "/home/alice",
        "/Users/bob",
        "/var/home/carol",  # ostree home layout
    ],
)
def test_workspace_sharing_blocked_true(workspace: str) -> None:
    """The filesystem root and user home dirs are blocked, host-agnostically."""
    assert workspace_sharing_blocked(workspace) is True


@pytest.mark.parametrize(
    "workspace",
    [
        None,  # no recorded cwd
        "",
        "/home/alice/project",  # a subdirectory of home is fine
        "/Users/bob/code",
        "/var/home/carol/repo",
        "/home",  # the parent container itself is not a home dir
        "/var/home",
        "/workspaces/omnigent",  # a project checkout, not a home
        "/srv/work",
        "/tmp/session",
    ],
)
def test_workspace_sharing_blocked_false(workspace: str | None) -> None:
    """A subdirectory / project / arbitrary path (or no cwd) is shareable."""
    assert workspace_sharing_blocked(workspace) is False


# ── RESTRICTED_READ_ONLY gate — home/root cwd blocked entirely ───────


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_COMMENT])
@pytest.mark.parametrize("blocked_workspace", ["/", "/home/alice", "/root"])
async def test_restricted_blocks_home_or_root_session_even_read(
    db_uri: str, tmp_path: Path, blocked_workspace: str, level: int
) -> None:
    """RESTRICTED_READ_ONLY rejects *all* grants (even read or comment) on a
    session whose cwd is a home dir or the filesystem root."""
    app, sid = _seed_owned_session(
        db_uri,
        tmp_path,
        sharing_mode=SharingMode.RESTRICTED_READ_ONLY,
        workspace=blocked_workspace,
        comment_sharing=True,
    )
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": level},
        )
        assert resp.status_code == 403, resp.text
        assert "cannot be shared" in resp.text.lower()


async def test_restricted_allows_read_on_normal_session(db_uri: str, tmp_path: Path) -> None:
    """RESTRICTED_READ_ONLY behaves like READ_ONLY for a non-home/root cwd:
    a read grant is allowed, an edit grant is rejected."""
    app, sid = _seed_owned_session(
        db_uri,
        tmp_path,
        sharing_mode=SharingMode.RESTRICTED_READ_ONLY,
        workspace="/home/alice/project",
    )
    async with _client(app, _OWNER) as c:
        ok = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_READ},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["level"] == LEVEL_READ

        denied = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_EDIT},
        )
        assert denied.status_code == 403, denied.text
        assert "read-only" in denied.text.lower()


async def test_restricted_allows_read_when_no_workspace(db_uri: str, tmp_path: Path) -> None:
    """A session with no recorded cwd is not treated as home/root — a read
    grant is allowed under RESTRICTED_READ_ONLY."""
    app, sid = _seed_owned_session(
        db_uri, tmp_path, sharing_mode=SharingMode.RESTRICTED_READ_ONLY, workspace=None
    )
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_READ},
        )
        assert resp.status_code == 200, resp.text


# ── File-backed override: persistence + create_app precedence ────────


def test_override_file_roundtrip(tmp_path: Path) -> None:
    """write/read round-trips the override; an unset file reads as None."""
    assert read_sharing_mode_override() is None
    write_sharing_mode_override(SharingMode.RESTRICTED_READ_ONLY)
    assert resolve_sharing_mode_path().exists()
    assert read_sharing_mode_override() is SharingMode.RESTRICTED_READ_ONLY


def test_override_beats_env_default(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When an override file exists, create_app's default resolver returns it,
    ignoring the env default; the path is marked editable."""
    monkeypatch.setenv("OMNIGENT_SHARING_MODE", "on")
    write_sharing_mode_override(SharingMode.OFF)
    app = _build_app(db_uri, tmp_path)  # None → file-backed default
    assert app.state.sharing_mode() is SharingMode.OFF
    assert app.state.sharing_mode_writable is True


def test_env_default_used_when_no_override(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no override file, the env default applies."""
    monkeypatch.setenv("OMNIGENT_SHARING_MODE", "read_only")
    app = _build_app(db_uri, tmp_path)
    assert app.state.sharing_mode() is SharingMode.READ_ONLY


# ── Admin route: GET / PUT /v1/sharing ───────────────────────────────


async def test_get_reports_state(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_SHARING_MODE", "on")
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as c:
        resp = await c.get("/v1/sharing")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["sharing_mode"] == "on"
        assert body["editable"] is True
        assert body["options"] == ["on", "read_only", "restricted_read_only", "off"]


async def test_put_sets_mode_and_persists(db_uri: str, tmp_path: Path) -> None:
    """An admin PUT persists the override; GET, /v1/info, and the live
    resolver all reflect it."""
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as c:
        put = await c.put("/v1/sharing", json={"sharing_mode": "restricted_read_only"})
        assert put.status_code == 200, put.text
        assert put.json()["sharing_mode"] == "restricted_read_only"

        assert (await c.get("/v1/sharing")).json()["sharing_mode"] == "restricted_read_only"
        assert (await c.get("/v1/info")).json()["sharing_mode"] == "restricted_read_only"
        assert app.state.sharing_mode() is SharingMode.RESTRICTED_READ_ONLY
        assert read_sharing_mode_override() is SharingMode.RESTRICTED_READ_ONLY


async def test_put_rejects_unknown_value(db_uri: str, tmp_path: Path) -> None:
    """A typo'd tier is a 400 — no silent fail-open coercion on an admin PUT."""
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as c:
        resp = await c.put("/v1/sharing", json={"sharing_mode": "bogus"})
        assert resp.status_code == 400, resp.text
        # unchanged: nothing was persisted
        assert read_sharing_mode_override() is None


@pytest.mark.parametrize("email,status", [(None, 401), ("intruder@sharing.test", 403)])
async def test_admin_endpoint_requires_admin(
    db_uri: str, tmp_path: Path, email: str | None, status: int
) -> None:
    """Only authenticated admins can read or write the server-wide settings."""
    app = _admin_app(db_uri, tmp_path)  # only _ADMIN is an admin
    async with _client(app, email) as c:
        assert (await c.get("/v1/sharing")).status_code == status
        for body in ({"sharing_mode": "off"}, {"peer_session_messaging": False}):
            put = await c.put("/v1/sharing", json=body)
            assert put.status_code == status, put.text
    assert read_sharing_mode_override() is None
    assert not (sharing_settings.resolve_data_dir() / "peer_session_messaging").exists()


async def test_put_rejected_when_not_writable(db_uri: str, tmp_path: Path) -> None:
    """A deployment-managed mode (static/callable) reports editable=false and
    rejects writes."""
    app = _admin_app(db_uri, tmp_path, sharing_mode=SharingMode.ON)
    async with _client(app, _ADMIN) as c:
        assert (await c.get("/v1/sharing")).json()["editable"] is False
        put = await c.put("/v1/sharing", json={"sharing_mode": "off"})
        assert put.status_code == 403, put.text


async def test_put_requires_a_field(db_uri: str, tmp_path: Path) -> None:
    """An empty body updates nothing and is a 400."""
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as c:
        resp = await c.put("/v1/sharing", json={})
        assert resp.status_code == 400, resp.text


async def test_peer_messaging_setting_persists_across_apps(db_uri: str, tmp_path: Path) -> None:
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as admin:
        state = (await admin.get("/v1/sharing")).json()
        assert state["peer_session_messaging_enabled"] is True
        assert state["peer_session_messaging_editable"] is True
    for enabled in (False, True):
        async with _client(app, _ADMIN) as admin:
            response = await admin.put("/v1/sharing", json={"peer_session_messaging": enabled})
            assert response.status_code == 200, response.text
            assert response.json()["peer_session_messaging_enabled"] is enabled
            assert response.json()["peer_session_messaging_editable"] is True
        sharing_settings._cache.clear()
        app = _admin_app(db_uri, tmp_path)
        async with _client(app, _ADMIN) as admin:
            state = (await admin.get("/v1/sharing")).json()
            assert state["peer_session_messaging_enabled"] is enabled


_LOCKED = "managed by this deployment"


@pytest.mark.parametrize("pinned", [False, True])
async def test_pinned_peer_messaging_ignores_file_and_rejects_updates(
    db_uri: str, tmp_path: Path, pinned: bool
) -> None:
    sharing_settings.write_peer_session_messaging_override(not pinned)
    app = _admin_app(db_uri, tmp_path, peer_session_messaging=pinned)
    assert app.state.peer_session_messaging() is pinned
    async with _client(app, _ADMIN) as admin:
        state = (await admin.get("/v1/sharing")).json()
        assert state["peer_session_messaging_enabled"] is pinned
        assert state["peer_session_messaging_editable"] is False
        response = await admin.put(
            "/v1/sharing", json={"sharing_mode": "off", "peer_session_messaging": pinned}
        )
        assert response.status_code == 403, response.text
        assert _LOCKED in response.json()["error"]["message"]
    assert read_sharing_mode_override() is None
    saved = (sharing_settings.resolve_data_dir() / "peer_session_messaging").read_text()
    assert saved == ("off\n" if pinned else "on\n")


async def test_peer_messaging_callable_pin_is_read_per_request(
    db_uri: str, tmp_path: Path
) -> None:
    current = {"enabled": True}
    app = _admin_app(db_uri, tmp_path, peer_session_messaging=lambda: current["enabled"])
    async with _client(app, _ADMIN) as admin:
        for enabled in (True, False, True):
            current["enabled"] = enabled
            state = (await admin.get("/v1/sharing")).json()
            assert state["peer_session_messaging_enabled"] is enabled
            assert state["peer_session_messaging_editable"] is False


@pytest.mark.parametrize("feature", ["peer_session_messaging", "session_orchestration"])
async def test_pinned_peer_messaging_keeps_deployment_limits(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    monkeypatch.setenv("OMNIGENT_FEATURES", f"-{feature}")
    app = _admin_app(db_uri, tmp_path, peer_session_messaging=True)
    assert app.state.peer_session_messaging() is False
    async with _client(app, _ADMIN) as admin:
        state = (await admin.get("/v1/sharing")).json()
        assert state["peer_session_messaging_enabled"] is False
        assert state["peer_session_messaging_editable"] is False
        response = await admin.put("/v1/sharing", json={"peer_session_messaging": True})
        assert response.status_code == 403, response.text
        message = response.json()["error"]["message"]
        assert message == "Messaging other sessions is disabled by this deployment."


@pytest.mark.parametrize("feature", ["peer_session_messaging", "session_orchestration"])
async def test_deployment_disabled_peer_messaging_rejects_mixed_update(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    monkeypatch.setenv("OMNIGENT_FEATURES", f"-{feature}")
    sharing_settings.write_peer_session_messaging_override(True)
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as admin:
        state = (await admin.get("/v1/sharing")).json()
        assert state["peer_session_messaging_enabled"] is False
        assert state["peer_session_messaging_editable"] is False
        response = await admin.put(
            "/v1/sharing", json={"sharing_mode": "off", "peer_session_messaging": False}
        )
        assert response.status_code == 403, response.text
    assert read_sharing_mode_override() is None
    assert (sharing_settings.resolve_data_dir() / "peer_session_messaging").read_text() == "on\n"


@pytest.mark.parametrize(
    "body,status",
    [
        ({"sharing_mode": "off", "peer_session_messaging": "false"}, 422),
        ({"sharing_mode": "off", "peer_session_messaging": 0}, 422),
        ({"sharing_mode": "off", "peer_session_messaging": 1}, 422),
        ({"sharing_mode": "typo", "peer_session_messaging": False}, 400),
    ],
)
async def test_peer_messaging_validates_mixed_update_before_writes(
    db_uri: str, tmp_path: Path, body: dict[str, object], status: int
) -> None:
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as admin:
        response = await admin.put("/v1/sharing", json=body)
        assert response.status_code == status, response.text
    assert read_sharing_mode_override() is None
    assert not (sharing_settings.resolve_data_dir() / "peer_session_messaging").exists()


@pytest.mark.parametrize(
    "raw,error,enabled",
    [
        (None, None, True),
        ("on", None, True),
        ("off", None, False),
        ("", None, False),
        ("typo", None, False),
        ("off", "read_text", False),
        ("off", "stat", False),
    ],
)
def test_peer_messaging_override_values(
    raw: str | None, error: str | None, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = sharing_settings.resolve_data_dir() / "peer_session_messaging"
    if raw is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw)
    if error is not None:
        sharing_settings.write_peer_session_messaging_override(False)
        if error == "stat":
            assert (
                sharing_settings.peer_session_messaging_enabled(resolve_feature_flags({})) is False
            )
        original = getattr(Path, error)

        def storage_error(self, *args, **kwargs):
            if self == path:
                raise OSError(errno.EIO, "Storage unavailable")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, error, storage_error)
        assert sharing_settings._read_override_text(path) is None
    assert sharing_settings.peer_session_messaging_enabled(resolve_feature_flags({})) is enabled


def test_sibling_destination_override_is_live_and_defaults_to_any_host(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    assert app.state.sibling_session_destinations() is SiblingSessionDestinations.ANY_HOST
    assert read_sibling_session_destinations_override() is None

    write_sibling_session_destinations_override(
        SiblingSessionDestinations.CURRENT_HOST_OR_NEW_SANDBOX
    )
    assert (
        app.state.sibling_session_destinations()
        is SiblingSessionDestinations.CURRENT_HOST_OR_NEW_SANDBOX
    )


@pytest.mark.parametrize("operation", ["stat", "read_text"])
def test_unreadable_sibling_destination_override_stays_restricted(
    tmp_path, monkeypatch, operation
):
    monkeypatch.setattr(sharing_settings, "resolve_data_dir", lambda: tmp_path)
    write_sibling_session_destinations_override(SiblingSessionDestinations.ANY_HOST)
    assert read_sibling_session_destinations_override() is SiblingSessionDestinations.ANY_HOST

    def unreadable(*args, **kwargs):
        raise PermissionError("policy unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(Path, operation, unreadable)
        assert (
            read_sibling_session_destinations_override() is SiblingSessionDestinations.CURRENT_HOST
        )


@pytest.mark.parametrize("contents", [b"", b"typo", b"\xff"])
def test_invalid_sibling_destination_file_stays_restricted(tmp_path, monkeypatch, contents):
    monkeypatch.setattr(sharing_settings, "resolve_data_dir", lambda: tmp_path)
    (tmp_path / "sibling_session_destinations").write_bytes(contents)
    assert read_sibling_session_destinations_override() is SiblingSessionDestinations.CURRENT_HOST


async def test_admin_updates_sibling_destinations_and_info_live(
    db_uri: str, tmp_path: Path
) -> None:
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as client:
        state = (await client.get("/v1/sharing")).json()
        assert state["sibling_session_destinations"] == "any_host"
        assert state["sibling_session_destinations_editable"] is True
        assert state["sibling_session_destinations_options"] == [
            "current_host",
            "current_host_or_new_sandbox",
            "any_host",
        ]

        updated = await client.put(
            "/v1/sharing",
            json={"sibling_session_destinations": "current_host_or_new_sandbox"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["sibling_session_destinations"] == ("current_host_or_new_sandbox")
        assert (await client.get("/v1/info")).json()["sibling_session_destinations"] == (
            "current_host_or_new_sandbox"
        )
        assert (
            read_sibling_session_destinations_override()
            is SiblingSessionDestinations.CURRENT_HOST_OR_NEW_SANDBOX
        )

        invalid = await client.put(
            "/v1/sharing", json={"sibling_session_destinations": "other_sandbox"}
        )
        assert invalid.status_code == 400, invalid.text
        assert app.state.sibling_session_destinations() is (
            SiblingSessionDestinations.CURRENT_HOST_OR_NEW_SANDBOX
        )


@pytest.mark.parametrize("dynamic", [False, True])
async def test_pinned_sibling_destinations_ignore_file_and_reject_updates(
    db_uri: str, tmp_path: Path, dynamic: bool
) -> None:
    write_sibling_session_destinations_override(SiblingSessionDestinations.ANY_HOST)
    current = {"value": "current_host_or_new_sandbox"}
    pinned = (lambda: current["value"]) if dynamic else "current_host_or_new_sandbox"
    app = _admin_app(db_uri, tmp_path, sibling_session_destinations=pinned)
    async with _client(app, _ADMIN) as admin:
        state = (await admin.get("/v1/sharing")).json()
        assert state["sibling_session_destinations"] == "current_host_or_new_sandbox"
        assert state["sibling_session_destinations_editable"] is False
        info = (await admin.get("/v1/info")).json()
        assert info["sibling_session_destinations"] == "current_host_or_new_sandbox"
        for value in ("any_host", "other_sandbox"):
            response = await admin.put(
                "/v1/sharing",
                json={"sharing_mode": "off", "sibling_session_destinations": value},
            )
            assert response.status_code == 403, response.text
            assert _LOCKED in response.json()["error"]["message"]
        if dynamic:
            current["value"] = "current_host"
            state = (await admin.get("/v1/sharing")).json()
            assert state["sibling_session_destinations"] == "current_host"
    assert read_sharing_mode_override() is None
    assert read_sibling_session_destinations_override() is SiblingSessionDestinations.ANY_HOST


@pytest.mark.parametrize("pinned", ["typo", lambda: "typo"], ids=["static", "callable"])
def test_pinned_sibling_destination_coerces_unknown_to_current_host(
    db_uri: str, tmp_path: Path, pinned: object
) -> None:
    app = _build_app(db_uri, tmp_path, sibling_session_destinations=pinned)  # type: ignore[arg-type]
    assert app.state.sibling_session_destinations() is SiblingSessionDestinations.CURRENT_HOST


# ── Whether the Sharing page can change anything (GET /v1/info) ──────

# Each setting the Sharing page shows: its create_app parameter, and its GET /v1/sharing flag.
_SHARING_PAGE_EDITABLE = {
    "sharing_mode": "editable",
    "public_sharing": "public_sharing_editable",
    "public_sharing_max_level": "public_sharing_max_level_editable",
    "default_public_sessions": "default_public_sessions_editable",
    "peer_session_messaging": "peer_session_messaging_editable",
}


def _sharing_page_pinned_app(
    db_uri: str, tmp_path: Path, *, unpinned: str | None = None
) -> FastAPI:
    """An admin app whose deployment sets every Sharing page setting but ``unpinned``."""
    return _admin_app(
        db_uri,
        tmp_path,
        sharing_mode=None if unpinned == "sharing_mode" else SharingMode.ON,
        public_sharing=None if unpinned == "public_sharing" else True,
        public_sharing_max_level=None if unpinned == "public_sharing_max_level" else "read",
        default_public_sessions=None if unpinned == "default_public_sessions" else "off",
        peer_session_messaging=None if unpinned == "peer_session_messaging" else True,
    )


async def test_info_reports_sharing_settings_editable_by_default(
    db_uri: str, tmp_path: Path
) -> None:
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as admin:
        info = (await admin.get("/v1/info")).json()
        state = (await admin.get("/v1/sharing")).json()
    assert info["sharing_settings_editable"] is True
    assert all(state[flag] for flag in _SHARING_PAGE_EDITABLE.values())


@pytest.mark.parametrize("unpinned", [None, *_SHARING_PAGE_EDITABLE])
async def test_info_reports_sharing_settings_editable_while_one_setting_is(
    db_uri: str, tmp_path: Path, unpinned: str | None
) -> None:
    app = _sharing_page_pinned_app(db_uri, tmp_path, unpinned=unpinned)
    async with _client(app, _ADMIN) as admin:
        info = (await admin.get("/v1/info")).json()
        state = (await admin.get("/v1/sharing")).json()
    editable = [name for name, flag in _SHARING_PAGE_EDITABLE.items() if state[flag]]
    assert editable == ([] if unpinned is None else [unpinned])
    assert info["sharing_settings_editable"] is (unpinned is not None)


async def test_sharing_settings_editable_leaves_out_nested_agent_destinations(
    db_uri: str, tmp_path: Path
) -> None:
    # Admin > General edits nested agent destinations, not the Sharing page.
    app = _sharing_page_pinned_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as admin:
        info = (await admin.get("/v1/info")).json()
        state = (await admin.get("/v1/sharing")).json()
    assert state["sibling_session_destinations_editable"] is True
    assert info["sharing_settings_editable"] is False


@pytest.mark.parametrize("feature", ["peer_session_messaging", "session_orchestration"])
async def test_sharing_settings_editable_skips_peer_messaging_the_deployment_turns_off(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    monkeypatch.setenv("OMNIGENT_FEATURES", f"-{feature}")
    app = _sharing_page_pinned_app(db_uri, tmp_path, unpinned="peer_session_messaging")
    async with _client(app, _ADMIN) as admin:
        info = (await admin.get("/v1/info")).json()
        state = (await admin.get("/v1/sharing")).json()
    assert state["peer_session_messaging_editable"] is False
    assert info["sharing_settings_editable"] is False


# ── Public-access switch (OMNIGENT_PUBLIC_SHARING) ───────────────────


def test_public_sharing_defaults_enabled(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No arg + unset env → public sharing is enabled, file-editable."""
    monkeypatch.delenv("OMNIGENT_PUBLIC_SHARING", raising=False)
    app = _build_app(db_uri, tmp_path)
    assert app.state.public_sharing() is True
    assert app.state.public_sharing_writable is True


@pytest.mark.parametrize(
    "raw,expected", [("0", False), ("false", False), ("no", False), ("1", True), ("on", True)]
)
def test_public_sharing_reads_env_var(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool
) -> None:
    """``OMNIGENT_PUBLIC_SHARING`` is the top-level default when no arg is given."""
    monkeypatch.setenv("OMNIGENT_PUBLIC_SHARING", raw)
    app = _build_app(db_uri, tmp_path)
    assert app.state.public_sharing() is expected


def test_public_static_value_is_not_writable(db_uri: str, tmp_path: Path) -> None:
    """An explicit bool is authoritative and not admin-editable."""
    app = _build_app(db_uri, tmp_path, public_sharing=False)
    assert app.state.public_sharing() is False
    assert app.state.public_sharing_writable is False


def test_public_override_roundtrip_and_precedence(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The override file round-trips and beats the env default."""
    assert read_public_sharing_override() is None
    monkeypatch.setenv("OMNIGENT_PUBLIC_SHARING", "1")
    write_public_sharing_override(False)
    assert read_public_sharing_override() is False
    app = _build_app(db_uri, tmp_path)  # None → file-backed default
    assert app.state.public_sharing() is False


async def test_info_reports_public_sharing(db_uri: str, tmp_path: Path) -> None:
    app_on = _build_app(db_uri, tmp_path, public_sharing=True)
    async with _client(app_on) as c:
        assert (await c.get("/v1/info")).json()["public_sharing_enabled"] is True
    app_off = _build_app(db_uri, tmp_path, public_sharing=False)
    async with _client(app_off) as c:
        assert (await c.get("/v1/info")).json()["public_sharing_enabled"] is False


async def test_public_grant_blocked_when_disabled(db_uri: str, tmp_path: Path) -> None:
    """When public sharing is off, the ``__public__`` grant is 403 — but a
    normal user grant still succeeds (the two switches are independent)."""
    app, sid = _seed_owned_session(db_uri, tmp_path, public_sharing=False)
    async with _client(app, _OWNER) as c:
        public = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_READ},
        )
        assert public.status_code == 403, public.text
        assert "public access has been disabled" in public.text.lower()

        user = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_READ},
        )
        assert user.status_code == 200, user.text


async def test_public_grant_allowed_when_enabled(db_uri: str, tmp_path: Path) -> None:
    """The default (public enabled) still lets a ``__public__`` read grant through."""
    app, sid = _seed_owned_session(db_uri, tmp_path, public_sharing=True)
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_READ},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["level"] == LEVEL_READ


async def test_admin_get_reports_public_state(db_uri: str, tmp_path: Path) -> None:
    app = _admin_app(db_uri, tmp_path)
    async with _client(app, _ADMIN) as c:
        body = (await c.get("/v1/sharing")).json()
        assert body["public_sharing_enabled"] is True
        assert body["public_sharing_editable"] is True


async def test_admin_put_disables_public_and_gate_follows(db_uri: str, tmp_path: Path) -> None:
    """An admin PUT of public_sharing=false persists, is reflected in /v1/info,
    and makes the grant gate reject the ``__public__`` grant."""
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.ensure_user(_ADMIN, is_admin=True)
    conv = SqlAlchemyConversationStore(db_uri).create_conversation()
    permission_store.grant(_ADMIN, conv.id, LEVEL_OWNER)
    app = _build_app(
        db_uri,
        tmp_path,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
    )
    async with _client(app, _ADMIN) as c:
        put = await c.put("/v1/sharing", json={"public_sharing": False})
        assert put.status_code == 200, put.text
        assert put.json()["public_sharing_enabled"] is False

        assert (await c.get("/v1/info")).json()["public_sharing_enabled"] is False
        assert read_public_sharing_override() is False

        blocked = await c.put(
            f"/v1/sessions/{conv.id}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_READ},
        )
        assert blocked.status_code == 403, blocked.text


async def test_admin_put_public_rejected_when_not_writable(db_uri: str, tmp_path: Path) -> None:
    """A deployment-managed public setting reports not-editable and rejects writes."""
    app = _admin_app(db_uri, tmp_path, public_sharing=True)
    async with _client(app, _ADMIN) as c:
        assert (await c.get("/v1/sharing")).json()["public_sharing_editable"] is False
        put = await c.put("/v1/sharing", json={"public_sharing": False})
        assert put.status_code == 403, put.text


async def test_admin_put_is_atomic_across_mixed_writability(db_uri: str, tmp_path: Path) -> None:
    """A both-fields PUT where only one setting is file-backed rejects the whole
    request without persisting the writable half (no partial apply).

    Mode is file-backed (editable); public access is deployment-managed (a
    callable, not editable). Setting both must 403 on public *before* the mode
    override is written.
    """
    app = _admin_app(db_uri, tmp_path, public_sharing=lambda: True)
    async with _client(app, _ADMIN) as c:
        resp = await c.put("/v1/sharing", json={"sharing_mode": "off", "public_sharing": False})
        assert resp.status_code == 403, resp.text
        # The writable half must NOT have been persisted (no partial apply).
        assert read_sharing_mode_override() is None


# ── Read-only collaborators may set personal preferences ─────────────


@pytest.mark.parametrize(
    ("label_key", "value"),
    [("omnigent.pinned", "1721760000000"), ("omnigent.muted", "1")],
    ids=["pin", "mute"],
)
async def test_read_only_grantee_sets_preference_only_for_themselves(
    db_uri: str, tmp_path: Path, label_key: str, value: str
) -> None:
    """READ collaborators can set and clear preferences without affecting the owner."""
    from omnigent.db.utils import generate_agent_id
    from omnigent.stores.conversation_store import muted_label_key, pinned_label_key

    scoped_key = pinned_label_key if label_key == "omnigent.pinned" else muted_label_key
    permission_store = SqlAlchemyPermissionStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="preference-agent", bundle_location="test:///bundle")
    conv = conversation_store.create_conversation(agent_id=agent_id)
    permission_store.ensure_user(_OWNER)
    permission_store.grant(_OWNER, conv.id, LEVEL_OWNER)
    permission_store.ensure_user(_GRANTEE)
    permission_store.grant(_GRANTEE, conv.id, LEVEL_READ)
    app = _build_app(
        db_uri,
        tmp_path,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
    )

    async with _client(app, _GRANTEE) as c:
        resp = await c.patch(f"/v1/sessions/{conv.id}", json={"labels": {label_key: value}})
        assert resp.status_code == 200, resp.text
        assert resp.json()["labels"].get(label_key) == value
        if label_key == "omnigent.pinned":
            listed = await c.get("/v1/sessions?pinned=true")
            assert listed.status_code == 200, listed.text
            assert conv.id in [row["id"] for row in listed.json()["data"]]
    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert stored.labels.get(scoped_key(_GRANTEE)) == value

    async with _client(app, _OWNER) as c:
        owner_view = await c.get(f"/v1/sessions/{conv.id}")
        assert owner_view.status_code == 200, owner_view.text
        assert label_key not in owner_view.json()["labels"]

    async with _client(app, _GRANTEE) as c:
        resp = await c.patch(f"/v1/sessions/{conv.id}", json={"labels": {label_key: ""}})
        assert resp.status_code == 200, resp.text
    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert scoped_key(_GRANTEE) not in stored.labels


async def test_read_only_grantee_cannot_edit_other_labels(db_uri: str, tmp_path: Path) -> None:
    """The pin-only downgrade is narrow: a read-only collaborator PATCHing any
    non-pin field (or bundling one alongside the pin) still hits the edit gate."""
    from omnigent.db.utils import generate_agent_id

    permission_store = SqlAlchemyPermissionStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="pin-agent", bundle_location="test:///bundle")
    conv = conversation_store.create_conversation(agent_id=agent_id)
    permission_store.ensure_user(_OWNER)
    permission_store.grant(_OWNER, conv.id, LEVEL_OWNER)
    permission_store.ensure_user(_GRANTEE)
    permission_store.grant(_GRANTEE, conv.id, LEVEL_READ)
    app = _build_app(
        db_uri,
        tmp_path,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
    )

    async with _client(app, _GRANTEE) as c:
        # A non-pin label alone → edit required → 403.
        resp = await c.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"omni_project": "Moonshot"}},
        )
        assert resp.status_code == 403, resp.text
        # Pin bundled with another label → not pin-only → edit required → 403.
        resp = await c.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"omnigent.pinned": "1721760000000", "omni_project": "Moonshot"}},
        )
        assert resp.status_code == 403, resp.text
        # Same for a mute bundled with another label.
        resp = await c.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"omnigent.muted": "1", "omni_project": "Moonshot"}},
        )
        assert resp.status_code == 403, resp.text
    assert conversation_store.get_conversation(conv.id).labels == {}


@pytest.mark.parametrize("value", [None, "", "typo", 7])
def test_sibling_destinations_coerce_fails_closed(value) -> None:
    assert SiblingSessionDestinations.coerce(value) is SiblingSessionDestinations.CURRENT_HOST


# ── Comment-only grants (level 5) ─────────────────────────────────────


async def test_info_reports_comment_sharing(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off by default (the release feature is unset); a static value wins."""
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    async with _client(_build_app(db_uri, tmp_path)) as c:
        assert (await c.get("/v1/info")).json()["comment_sharing_enabled"] is False
    async with _client(_build_app(db_uri, tmp_path, comment_sharing=True)) as c:
        assert (await c.get("/v1/info")).json()["comment_sharing_enabled"] is True


def test_comment_sharing_follows_release_feature(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_FEATURES", "comment_sharing")
    assert _build_app(db_uri, tmp_path).state.comment_sharing() is True


def test_comment_sharing_callable_is_resolved_per_request(db_uri: str, tmp_path: Path) -> None:
    enabled = {"value": False}
    app = _build_app(db_uri, tmp_path, comment_sharing=lambda: enabled["value"])
    assert app.state.comment_sharing() is False
    enabled["value"] = True
    assert app.state.comment_sharing() is True


async def test_comment_grants_follow_live_comment_sharing_flag(
    db_uri: str, tmp_path: Path
) -> None:
    """A rollout flipping the release feature governs the next grant, with no restart."""
    rollout = {"comment_sharing": False}

    class RolloutFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return feature is Feature.COMMENT_SHARING and rollout["comment_sharing"]

    app, sid = _seed_owned_session(db_uri, tmp_path, feature_flags=RolloutFlags())
    grant = {"user_id": _GRANTEE, "level": LEVEL_COMMENT}
    capable = {PERMISSION_LEVELS_HEADER: "comment"}
    async with _client(app, _OWNER) as c:
        off = await c.put(f"/v1/sessions/{sid}/permissions", json=grant, headers=capable)
        assert off.status_code == 403, off.text

        rollout["comment_sharing"] = True
        on = await c.put(f"/v1/sessions/{sid}/permissions", json=grant, headers=capable)
        assert on.status_code == 200, on.text
        assert on.json()["level"] == LEVEL_COMMENT

        rollout["comment_sharing"] = False
        rolled_back = await c.put(f"/v1/sessions/{sid}/permissions", json=grant, headers=capable)
        assert rolled_back.status_code == 403, rolled_back.text


async def test_comment_grant_rejected_when_comment_sharing_off(
    db_uri: str, tmp_path: Path
) -> None:
    app, sid = _seed_owned_session(db_uri, tmp_path, comment_sharing=False)
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_COMMENT},
        )
        assert resp.status_code == 403, resp.text
        assert "comment access is not enabled" in resp.text.lower()


@pytest.mark.parametrize(
    "mode", [SharingMode.ON, SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY]
)
async def test_comment_grant_allowed_wherever_read_is(
    db_uri: str, tmp_path: Path, mode: SharingMode
) -> None:
    """COMMENT is capped like READ, so the read-only sharing modes allow it."""
    app, sid = _seed_owned_session(
        db_uri, tmp_path, sharing_mode=mode, workspace="/srv/project", comment_sharing=True
    )
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": LEVEL_COMMENT},
            headers={PERMISSION_LEVELS_HEADER: "comment"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["level"] == LEVEL_COMMENT


async def test_comment_grants_read_as_read_to_clients_without_the_capability(
    db_uri: str, tmp_path: Path
) -> None:
    """An older Share dialog only knows read/edit; the stored grant stays 5."""
    app, sid = _seed_owned_session(db_uri, tmp_path, comment_sharing=True)
    capable = {PERMISSION_LEVELS_HEADER: "comment"}
    async with _client(app, _OWNER) as c:
        grant = {"user_id": _GRANTEE, "level": LEVEL_COMMENT}
        legacy_grant = await c.put(f"/v1/sessions/{sid}/permissions", json=grant)
        assert legacy_grant.status_code == 200, legacy_grant.text
        assert legacy_grant.json()["level"] == LEVEL_READ

        def grantee_level(body: dict) -> int:
            return next(p["level"] for p in body["permissions"] if p["user_id"] == _GRANTEE)

        legacy_list = await c.get(f"/v1/sessions/{sid}/permissions")
        assert grantee_level(legacy_list.json()) == LEVEL_READ
        capable_list = await c.get(f"/v1/sessions/{sid}/permissions", headers=capable)
        assert grantee_level(capable_list.json()) == LEVEL_COMMENT


@pytest.mark.parametrize("public_sharing_max_level", ["read", "edit"])
async def test_public_comment_grant_rejected(
    db_uri: str, tmp_path: Path, public_sharing_max_level: str
) -> None:
    """Public access is never comment-only, even under an edit ceiling that
    COMMENT ranks below."""
    app, sid = _seed_owned_session(
        db_uri,
        tmp_path,
        comment_sharing=True,
        public_sharing_max_level=public_sharing_max_level,
    )
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": RESERVED_USER_PUBLIC, "level": LEVEL_COMMENT},
        )
        assert resp.status_code == 400, resp.text
        # Refused by the public ceiling: Comment's raw level (5) exceeds both ceilings.
        assert "Public access is limited to" in resp.text


@pytest.mark.parametrize(
    ("level", "stored"),
    [
        pytest.param(LEVEL_READ, LEVEL_READ, id="read"),
        pytest.param(LEVEL_EDIT, LEVEL_EDIT, id="edit"),
        pytest.param(LEVEL_MANAGE, LEVEL_MANAGE, id="manage"),
        pytest.param(LEVEL_COMMENT, LEVEL_COMMENT, id="comment"),
        pytest.param("2", LEVEL_EDIT, id="edit-as-string"),
        pytest.param("5", LEVEL_COMMENT, id="comment-as-string"),
        pytest.param(2.0, LEVEL_EDIT, id="edit-as-whole-float"),
        pytest.param(0, None, id="zero"),
        pytest.param(LEVEL_OWNER, None, id="owner"),
        pytest.param(6, None, id="six"),
        pytest.param(-1, None, id="negative"),
        pytest.param(2.5, None, id="fraction"),
        pytest.param("two", None, id="word"),
        pytest.param(None, None, id="null"),
    ],
)
async def test_grant_accepts_only_the_grantable_set(
    db_uri: str, tmp_path: Path, level: object, stored: int | None
) -> None:
    """Numeric strings still coerce as they did before the comment level; owner
    and unknown levels are refused before any store write."""
    app, sid = _seed_owned_session(db_uri, tmp_path, comment_sharing=True)
    async with _client(app, _OWNER) as c:
        resp = await c.put(
            f"/v1/sessions/{sid}/permissions",
            json={"user_id": _GRANTEE, "level": level},
            headers={PERMISSION_LEVELS_HEADER: "comment"},
        )
        if stored is None:
            assert resp.status_code == 422, resp.text
            listed = await c.get(f"/v1/sessions/{sid}/permissions")
            assert _GRANTEE not in {p["user_id"] for p in listed.json()["permissions"]}
        else:
            assert resp.status_code == 200, resp.text
            assert resp.json()["level"] == stored


# ── Leaving a shared session: create_app(session_leave=…) ──

_LEAVE_OFF = "Leaving a shared session is turned off on this server."


def _seed_shared_session(
    db_uri: str, tmp_path: Path, *, session_leave: bool | Callable[[], bool] = True
) -> tuple[FastAPI, str, SqlAlchemyPermissionStore]:
    """An ``_OWNER`` session shared read-only with ``_GRANTEE``, on a header-auth app."""
    permission_store = SqlAlchemyPermissionStore(db_uri)
    conv = SqlAlchemyConversationStore(db_uri).create_conversation()
    permission_store.ensure_user(_OWNER)
    permission_store.ensure_user(_GRANTEE)
    permission_store.grant(_OWNER, conv.id, LEVEL_OWNER)
    permission_store.grant(_GRANTEE, conv.id, LEVEL_READ)
    app = _build_app(
        db_uri,
        tmp_path,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        session_leave=session_leave,
    )
    return app, conv.id, permission_store


async def test_info_reports_session_leave(db_uri: str, tmp_path: Path) -> None:
    """On by default; a static value or a live callable is reported per request."""
    async with _client(_build_app(db_uri, tmp_path)) as c:
        assert (await c.get("/v1/info")).json()["session_leave_enabled"] is True
    async with _client(_build_app(db_uri, tmp_path, session_leave=False)) as c:
        assert (await c.get("/v1/info")).json()["session_leave_enabled"] is False
    allowed = {"value": False}
    async with _client(_build_app(db_uri, tmp_path, session_leave=lambda: allowed["value"])) as c:
        assert (await c.get("/v1/info")).json()["session_leave_enabled"] is False
        allowed["value"] = True
        assert (await c.get("/v1/info")).json()["session_leave_enabled"] is True


def _unreachable() -> bool:
    raise RuntimeError("access list unreachable")


@pytest.mark.parametrize("session_leave", [False, _unreachable], ids=["off", "failing-gate"])
async def test_self_leave_refused_when_turned_off(
    db_uri: str, tmp_path: Path, session_leave: bool | Callable[[], bool]
) -> None:
    """Leaving off, or a gate that raises: the grant stays and the owner still revokes it."""
    app, sid, store = _seed_shared_session(db_uri, tmp_path, session_leave=session_leave)
    async with _client(app, _GRANTEE) as c:
        resp = await c.delete(f"/v1/sessions/{sid}/permissions/{_GRANTEE}")
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["message"] == _LEAVE_OFF
    kept = store.get(_GRANTEE, sid)
    assert kept is not None and kept.level == LEVEL_READ
    async with _client(app, _OWNER) as c:
        revoked = await c.delete(f"/v1/sessions/{sid}/permissions/{_GRANTEE}")
    assert revoked.status_code == 204, revoked.text
    assert store.get(_GRANTEE, sid) is None


async def test_session_leave_is_resolved_per_request(db_uri: str, tmp_path: Path) -> None:
    allowed = {"value": False}
    app, sid, store = _seed_shared_session(
        db_uri, tmp_path, session_leave=lambda: allowed["value"]
    )
    async with _client(app, _GRANTEE) as c:
        refused = await c.delete(f"/v1/sessions/{sid}/permissions/{_GRANTEE}")
        assert refused.status_code == 403, refused.text
        allowed["value"] = True
        left = await c.delete(f"/v1/sessions/{sid}/permissions/{_GRANTEE}")
        assert left.status_code == 204, left.text
    assert store.get(_GRANTEE, sid) is None


async def test_earlier_leave_refusals_keep_precedence(db_uri: str, tmp_path: Path) -> None:
    """With leaving off, the owner's refusal and the no-access 404 still come first."""
    app, sid, _ = _seed_shared_session(db_uri, tmp_path, session_leave=False)
    async with _client(app, _OWNER) as c:
        owner = await c.delete(f"/v1/sessions/{sid}/permissions/{_OWNER}")
    assert owner.status_code == 403, owner.text
    assert owner.json()["error"]["message"] == (
        "Cannot leave a session you own. Delete or archive it instead."
    )
    stranger = "stranger@sharing.test"
    async with _client(app, stranger) as c:
        resp = await c.delete(f"/v1/sessions/{sid}/permissions/{stranger}")
    assert resp.status_code == 404, resp.text
