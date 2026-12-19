"""Integration tests for app-level routes."""

from __future__ import annotations

import asyncio
import gzip
import os
import threading
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.planes.routes import iter_effective_routes
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import app as app_module
from omnigent.server.auth import AuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import record_calling_threads

pytestmark = pytest.mark.asyncio


async def test_root_serves_html_landing_without_web_ui(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no web UI bundle, ``GET /`` serves a friendly HTML landing page
    (status 200) explaining the API-only state — not JSON metadata.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", tmp_path / "missing-web-ui")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "web UI" in resp.text
    assert "OMNIGENT_SKIP_WEB_UI" in resp.text


async def test_web_ui_static_files_send_cache_control_headers(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The SPA static mount advertises browser caching for cacheable assets.

    This exercises the real ``StaticFiles`` mount rather than a helper:
    ``/`` and extensionless routes return the HTML shell with revalidation,
    hashed Vite assets under ``assets/`` are immutable, and non-hashed
    static files receive a short cache lifetime.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    web_ui_dist = tmp_path / "web-ui"
    assets_dir = web_ui_dist / "assets"
    assets_dir.mkdir(parents=True)
    (web_ui_dist / "index.html").write_text("<!doctype html><div id='root'></div>")
    (assets_dir / "index-AbCd1234.js").write_text("console.log('cached');")
    (assets_dir / "large-AbCd1234.js").write_text(
        "const payload = '" + ("x" * app_module._WEB_UI_GZIP_MINIMUM_SIZE) + "';"
    )
    (web_ui_dist / "favicon.ico").write_bytes(b"\0\0ico")

    monkeypatch.setattr(app_module, "_WEB_UI_DIST", web_ui_dist)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        root = await client.get("/")
        fallback = await client.get("/c/session_123")
        asset = await client.get("/assets/index-AbCd1234.js")
        large_asset = await client.get(
            "/assets/large-AbCd1234.js",
            headers={"Accept-Encoding": "gzip"},
        )
        ranged_large_asset = await client.get(
            "/assets/large-AbCd1234.js",
            headers={"Accept-Encoding": "gzip", "Range": "bytes=0-19"},
        )
        icon = await client.get("/favicon.ico")
        root_not_modified = await client.get(
            "/",
            headers={"If-None-Match": root.headers["etag"]},
        )
        fallback_not_modified = await client.get(
            "/c/session_123",
            headers={"If-None-Match": fallback.headers["etag"]},
        )
        asset_not_modified = await client.get(
            "/assets/index-AbCd1234.js",
            headers={"If-None-Match": asset.headers["etag"]},
        )

    assert root.status_code == 200
    assert fallback.status_code == 200
    assert asset.status_code == 200
    assert large_asset.status_code == 200
    assert ranged_large_asset.status_code == 206
    assert icon.status_code == 200
    assert root_not_modified.status_code == 304
    assert fallback_not_modified.status_code == 304
    assert asset_not_modified.status_code == 304
    assert root.headers["etag"]
    assert fallback.headers["etag"] == root.headers["etag"]
    assert asset.headers["etag"]
    assert large_asset.headers["etag"]
    assert root.headers["cache-control"] == app_module._WEB_UI_HTML_CACHE_CONTROL
    assert fallback.headers["cache-control"] == app_module._WEB_UI_HTML_CACHE_CONTROL
    assert asset.headers["cache-control"] == app_module._WEB_UI_ASSET_CACHE_CONTROL
    assert large_asset.headers["cache-control"] == app_module._WEB_UI_ASSET_CACHE_CONTROL
    assert icon.headers["cache-control"] == app_module._WEB_UI_STATIC_CACHE_CONTROL
    assert "content-encoding" not in asset.headers
    assert large_asset.headers["content-encoding"] == "gzip"
    assert large_asset.headers["vary"] == "Accept-Encoding"
    assert "content-encoding" not in ranged_large_asset.headers
    assert ranged_large_asset.headers["content-range"].startswith("bytes 0-19/")
    assert ranged_large_asset.content == b"const payload = 'xxx"
    assert root_not_modified.headers["cache-control"] == app_module._WEB_UI_HTML_CACHE_CONTROL
    assert fallback_not_modified.headers["cache-control"] == app_module._WEB_UI_HTML_CACHE_CONTROL
    assert asset_not_modified.headers["cache-control"] == app_module._WEB_UI_ASSET_CACHE_CONTROL


async def test_web_ui_assets_gzip_once_off_the_event_loop(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Static assets are gzipped once, in a worker thread, and the bytes reused.

    Concurrent requests for one file share a single compression, and an
    edited file is compressed again, even while the old version's
    compression is still running. The encoded response keeps the file's
    headers with a matching ``Content-Length``; ``HEAD``, ranged and
    identity requests (including a ranged shell request) are served
    unencoded as before.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    web_ui_dist = tmp_path / "web-ui"
    assets_dir = web_ui_dist / "assets"
    assets_dir.mkdir(parents=True)
    (web_ui_dist / "index.html").write_text(
        "<!doctype html>" + "<link rel='modulepreload' href='/assets/x.js'>" * 64
    )
    asset = assets_dir / "chunk-AbCd1234.js"
    asset.write_text("export const v = '" + ("y" * 4096) + "';")
    compressions: list[tuple[str, int]] = []
    compress = app_module._gzip_web_ui_file
    # Compressions finish only once released, so the test controls which
    # requests overlap while one is still in flight.
    release = threading.Event()

    def gated_compress(path: str) -> bytes:
        body = compress(path)
        compressions.append((path, threading.get_ident()))
        assert release.wait(timeout=30)
        return body

    entered: list[int] = []
    gzip_file = app_module._SPAStaticFiles._gzip_file

    async def counting_gzip_file(self: object, path: str, stat_result: os.stat_result) -> bytes:
        # The in-flight lookup runs before the first await, so a request
        # counted here has already joined or started a compression.
        entered.append(stat_result.st_mtime_ns)
        return await gzip_file(self, path, stat_result)  # type: ignore[arg-type]

    async def until(condition: Callable[[], bool]) -> None:
        for _ in range(3000):
            if condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not reached")

    def bump(text: str, ns: int) -> None:
        stat = asset.stat()
        asset.write_text(text)
        os.utime(asset, ns=(stat.st_atime_ns, stat.st_mtime_ns + ns))

    monkeypatch.setattr(app_module, "_gzip_web_ui_file", gated_compress)
    monkeypatch.setattr(app_module._SPAStaticFiles, "_gzip_file", counting_gzip_file)
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", web_ui_dist)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    gzip_headers = {"Accept-Encoding": "gzip"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first_task = asyncio.create_task(
            client.get("/assets/chunk-AbCd1234.js", headers=gzip_headers)
        )
        second_task = asyncio.create_task(
            client.get("/assets/chunk-AbCd1234.js", headers=gzip_headers)
        )
        await until(lambda: len(entered) == 2)
        release.set()
        first, second = await asyncio.gather(first_task, second_task)
        assert len(compressions) == 1, compressions
        again = await client.get("/assets/chunk-AbCd1234.js", headers=gzip_headers)
        # Another path to the same physical file reuses its compression.
        os.link(asset, assets_dir / "chunk-alias.js")
        alias = await client.get("/assets/chunk-alias.js", headers=gzip_headers)
        assert len(compressions) == 1, compressions
        head = await client.head("/assets/chunk-AbCd1234.js", headers=gzip_headers)
        identity = await client.get(
            "/assets/chunk-AbCd1234.js", headers={"Accept-Encoding": "identity"}
        )
        ranged = await client.get(
            "/assets/chunk-AbCd1234.js", headers={**gzip_headers, "Range": "bytes=0-5"}
        )
        shell = await client.get("/", headers=gzip_headers)
        ranged_shell = await client.get("/", headers={**gzip_headers, "Range": "bytes=0-5"})
        # Edit the file while the old version's compression is in flight:
        # the request that stat'ed the new version must not take its bytes.
        release.clear()
        bump("export const v = '" + ("z" * 4096) + "';", 1_000_000_000)
        edited_task = asyncio.create_task(
            client.get("/assets/chunk-AbCd1234.js", headers=gzip_headers)
        )
        await until(lambda: len(compressions) == 2)
        bump("export const v = '" + ("w" * 4096) + "';", 1_000_000_000)
        newer_task = asyncio.create_task(
            client.get("/assets/chunk-AbCd1234.js", headers=gzip_headers)
        )
        await until(lambda: len(entered) == 6)
        release.set()
        edited, newer = await asyncio.gather(edited_task, newer_task)
        newer_identity = await client.get(
            "/assets/chunk-AbCd1234.js", headers={"Accept-Encoding": "identity"}
        )

    loop_thread = threading.get_ident()
    assert len(compressions) == 3, compressions
    assert all(thread != loop_thread for _path, thread in compressions)
    for response in (first, second, again, alias):
        assert response.status_code == 200
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "Accept-Encoding"
        assert response.headers["content-type"].startswith("text/javascript")
        assert response.headers["cache-control"] == app_module._WEB_UI_ASSET_CACHE_CONTROL
        assert response.headers["etag"] == identity.headers["etag"]
        assert int(response.headers["content-length"]) == len(gzip.compress(identity.content))
        assert response.content == identity.content
    assert "y" * 4096 in identity.text
    assert "content-encoding" not in identity.headers
    assert head.status_code == 200
    assert "content-encoding" not in head.headers
    assert ranged.status_code == 206
    assert "content-encoding" not in ranged.headers
    assert ranged.content == b"export"
    assert shell.headers["content-encoding"] == "gzip"
    assert shell.headers["cache-control"] == app_module._WEB_UI_HTML_CACHE_CONTROL
    assert shell.text.startswith("<!doctype html>")
    assert "content-encoding" not in ranged_shell.headers
    assert ranged_shell.text.startswith("<!doctype html>")
    assert edited.headers["content-encoding"] == "gzip"
    assert "z" * 4096 in edited.text
    assert newer.headers["content-encoding"] == "gzip"
    assert newer.headers["etag"] == newer_identity.headers["etag"]
    assert newer.content == newer_identity.content
    assert "w" * 4096 in newer.text


async def test_host_routes_not_mounted_without_host_store(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no host_store configured, the host tunnel + REST routers are not
    mounted at all — rather than mounted with a None store, which would
    AttributeError (swallowed by the tunnel's broad except) on every host
    connection. GET /v1/hosts therefore 404s.
    """
    # Disable the SPA fallback so an unmounted /v1/* path 404s instead of
    # being served index.html.
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", tmp_path / "missing-web-ui")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        # host_store intentionally omitted.
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/hosts")
    assert resp.status_code == 404, (
        "host routes must not be mounted when host_store is None — a "
        f"mounted-but-broken router would AttributeError. Got {resp.status_code}."
    )


async def test_host_routes_mounted_with_host_store(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a host_store configured, the host REST routes are mounted."""
    from omnigent.stores.host_store import HostStore

    monkeypatch.setattr(app_module, "_WEB_UI_DIST", tmp_path / "missing-web-ui")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        host_store=HostStore(db_uri),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/hosts")
    # Mounted → 200 with an (empty) host list, not 404.
    assert resp.status_code == 200, (
        f"host routes should be mounted when host_store is set; got {resp.status_code}."
    )
    assert resp.json() == {"hosts": []}


async def test_me_header_mode_behaviors(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Header-mode auth: reject missing header, accept valid, reject reserved.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture — pins
        ``OMNIGENT_AUTH_PROVIDER=header`` explicitly so an ambient
        ``OMNIGENT_AUTH_ENABLED=1`` in the shell can't flip this
        test into accounts mode (header is the env-unset default, but the
        explicit pin guarantees it), and clears
        ``OMNIGENT_LOCAL_SINGLE_USER`` so the strict (deployed
        multi-user) posture is under test.
    """
    from omnigent.server.auth import create_auth_provider

    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    auth_provider = create_auth_provider()
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=auth_provider,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        missing = await client.get("/v1/me")
        normal = await client.get(
            "/v1/me",
            headers={"X-Forwarded-Email": "alice@example.com"},
        )
        reserved = await client.get(
            "/v1/me",
            headers={"X-Forwarded-Email": "local"},
        )

    # Missing header fails closed: /v1/me itself stays
    # 200 (it's the identity probe the frontend bootstraps from) but
    # reports no user instead of resolving to a shared "local" identity.
    # is_admin is always present (mode-agnostic signal) and false with no user.
    assert missing.status_code == 200
    assert missing.json() == {"user_id": None, "is_admin": False}
    # Valid header returns the identity; alice has no admin flag set.
    assert normal.status_code == 200
    assert normal.json() == {"user_id": "alice@example.com", "is_admin": False}
    # Reserved name is rejected (returns None → route returns null).
    assert reserved.status_code == 200
    assert reserved.json() == {"user_id": None, "is_admin": False}


async def test_custom_auth_provider_skips_unified_login_routes(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
) -> None:
    class _CustomAuthProvider(AuthProvider):
        login_url = "/custom/login"

        def get_user_id(self, request: HTTPConnection) -> str | None:
            return "custom@example.com"

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=_CustomAuthProvider(),
    )

    assert "/auth/login" not in {route.path for route in iter_effective_routes(app.routes)}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1/me")

    assert response.status_code == 200
    assert response.json() == {"user_id": "custom@example.com", "is_admin": False}


async def test_me_is_admin_honors_admin_list_before_db_promotion(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/v1/me`` reports is_admin for an admin-list identity not yet promoted.

    The admin-gated routes (``/auth/users``, ``/auth/invite``) authorize on
    ``permission_store.is_admin(caller) or admin_list.is_admin(caller)``. If
    ``/v1/me`` checked only the DB flag, an identity freshly added to the
    admin-list file (before ``promote_if_listed`` runs at their next login)
    would be authorized by those routes yet see no admin chrome. This pins
    ``/v1/me`` to the same fallback so the SPA never under-reports.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pins header auth and points the admin-list file at a
        roster containing ``alice`` — whose DB row is intentionally left
        non-admin.
    """
    from omnigent.server.auth import create_auth_provider

    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    # Admin-list file lists alice; her DB row is never promoted.
    admin_file = tmp_path / "admins"
    admin_file.write_text("alice@example.com\n")
    monkeypatch.setenv("OMNIGENT_ADMIN_LIST_PATH", str(admin_file))

    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.ensure_user("alice@example.com")  # is_admin defaults False
    assert perm_store.is_admin("alice@example.com") is False

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        permission_store=perm_store,
        auth_provider=create_auth_provider(),
    )
    transport = httpx.ASGITransport(app=app)
    with monkeypatch.context() as mp:
        calling_threads = record_calling_threads(mp, perm_store, "is_admin")
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                "/v1/me",
                headers={"X-Forwarded-Email": "alice@example.com"},
            )

    # DB flag is still False, but the admin-list fallback flips is_admin True —
    # matching what /auth/users would authorize for the same caller.
    assert resp.status_code == 200
    assert resp.json() == {"user_id": "alice@example.com", "is_admin": True}
    assert calling_threads
    assert threading.get_ident() not in calling_threads


def _header_app(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    perm_store: SqlAlchemyPermissionStore,
) -> FastAPI:
    """Multi-user header-auth app whose admin-list file lists only alice."""
    from omnigent.server.auth import create_auth_provider

    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    admin_file = tmp_path / "admins"
    admin_file.write_text("alice@example.com\n")
    monkeypatch.setenv("OMNIGENT_ADMIN_LIST_PATH", str(admin_file))
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=perm_store,
        auth_provider=create_auth_provider(),
    )


async def test_me_promotes_listed_admin_so_admin_routes_authorize(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Header auth has no login step, so ``/v1/me`` promotes a listed admin.

    Without it, alice would see the Sharing page (``/v1/me`` reports the list)
    but get 403 from every route that checks only the database flag. Alice has
    no user row at all, the real header-mode case. Unlisted bob is not
    promoted, gets no row, and is still refused.
    """
    perm_store = SqlAlchemyPermissionStore(db_uri)
    assert not perm_store.user_exists("alice@example.com")
    app = _header_app(db_uri, tmp_path, monkeypatch, perm_store)
    alice = {"X-Forwarded-Email": "alice@example.com"}
    bob = {"X-Forwarded-Email": "bob@example.com"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/v1/sharing", headers=alice)).status_code == 403
        me = await client.get("/v1/me", headers=alice)
        sharing = await client.get("/v1/sharing", headers=alice)
        bob_me = await client.get("/v1/me", headers=bob)
        bob_sharing = await client.get("/v1/sharing", headers=bob)

    assert me.json() == {"user_id": "alice@example.com", "is_admin": True}
    assert perm_store.is_admin("alice@example.com") is True
    assert sharing.status_code == 200, sharing.text
    assert bob_me.json() == {"user_id": "bob@example.com", "is_admin": False}
    assert not perm_store.user_exists("bob@example.com")
    assert bob_sharing.status_code == 403


async def test_me_still_answers_when_admin_promotion_fails(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed promotion write is logged, not surfaced: ``/v1/me`` still
    returns 200 and still reports the listed admin, as it did before."""
    perm_store = SqlAlchemyPermissionStore(db_uri)
    app = _header_app(db_uri, tmp_path, monkeypatch, perm_store)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(perm_store, "set_admin", _fail)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        me = await client.get("/v1/me", headers={"X-Forwarded-Email": "alice@example.com"})

    assert me.status_code == 200
    assert me.json() == {"user_id": "alice@example.com", "is_admin": True}
    assert perm_store.is_admin("alice@example.com") is False


async def test_web_ui_serves_service_worker_uncached(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``sw.js`` is served from the SPA static mount with ``no-cache``.

    The PWA is retired and its tombstone ``sw.js`` was deleted in 0.11.0, but
    the header exemption must outlive it: a cached ``sw.js`` would otherwise
    shadow any service worker served at this path later.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    web_ui_dist = tmp_path / "web-ui"
    web_ui_dist.mkdir(parents=True)
    (web_ui_dist / "index.html").write_text("<!doctype html><div id='root'></div>")
    (web_ui_dist / "sw.js").write_text("self.addEventListener('activate', () => {});")

    monkeypatch.setattr(app_module, "_WEB_UI_DIST", web_ui_dist)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sw = await client.get("/sw.js")

    assert sw.status_code == 200
    assert sw.headers["cache-control"] == app_module._WEB_UI_HTML_CACHE_CONTROL


async def test_unmatched_api_path_404s_for_every_method(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An unmatched ``/v1`` path 404s regardless of HTTP method.

    The web UI is mounted at ``/`` and sees every unmatched request.
    Starlette's ``StaticFiles`` answers any non-GET with 405, which reads as
    "the endpoint exists, wrong method", so a client pointed at the wrong
    base URL (e.g. one carrying the workspace web-UI path) sees
    ``405 Method Not Allowed`` from ``POST /v1/sessions`` and blames the
    server instead of its own URL.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    web_ui_dist = tmp_path / "web-ui"
    web_ui_dist.mkdir(parents=True)
    (web_ui_dist / "index.html").write_text("<!doctype html><div id='root'></div>")
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", web_ui_dist)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # The reported crash: a base URL carrying the web-UI path, so the
        # bundled-create route never matches.
        prefixed = await client.post(
            "/omnigent/v1/sessions",
            data={"metadata": "{}"},
            files={"bundle": ("agent.tar.gz", b"x", "application/gzip")},
        )
        unmatched_post = await client.post("/v1/nope", json={})
        unmatched_get = await client.get("/v1/nope")
        # OPTIONS is covered too. No CORS middleware is installed, so a
        # preflight reaching this mount was already a 405 that no browser
        # could use; 404 is the more accurate answer, not a lost capability.
        unmatched_options = await client.request("OPTIONS", "/v1/nope")
        # An extensionless non-API path still gets the SPA shell.
        spa = await client.get("/c/conv_abc123")

    for resp in (prefixed, unmatched_post, unmatched_get, unmatched_options):
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "not_found"
    assert spa.status_code == 200
    assert "<div id='root'>" in spa.text
