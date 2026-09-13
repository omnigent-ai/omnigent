"""Tests for utility endpoints on the FastAPI app (health + version).

These endpoints are defined inline in ``create_app()`` in
``omnigent/server/app.py`` rather than in a route sub-module, so
they live here following the source ↔ test directory mirroring rule.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from PIL import Image

from omnigent.db.utils import get_or_create_engine
from omnigent.native.native_coding_agents import (
    ANTIGRAVITY_NATIVE_AGENT_NAME,
    QWEN_NATIVE_AGENT_NAME,
)
from omnigent.planes.routes import iter_effective_routes
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import app as server_app
from omnigent.server.proactive_agent import PROACTIVE_AGENT_NAME
from omnigent.server.seeded_agents import SEEDED_AGENTS_ENV
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.test_session_read_checkout_budget import meter_engine


@pytest.mark.asyncio
async def test_health_returns_ok(client: httpx.AsyncClient) -> None:
    """GET /health returns HTTP 200 and ``{"status": "ok"}``."""
    resp = await client.get("/health")
    assert resp.status_code == 200
    # Exact shape — a regression that changes the key name or value
    # would break health-check integrations that parse this response.
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_version_returns_source_of_truth_version(
    client: httpx.AsyncClient,
) -> None:
    """GET /api/version returns ``omnigent.version.VERSION``.

    The endpoint surfaces the shared source-of-truth constant, authoritative
    regardless of how the package was installed. We deliberately do NOT assert
    against ``importlib.metadata.version`` here: that is a frozen build-time
    snapshot which can legitimately differ from ``VERSION`` (stale editable
    install, or ``"source"`` placeholder metadata) — asserting equality would
    re-couple to exactly the metadata this change moved off of.
    """
    from omnigent.version import VERSION

    resp = await client.get("/api/version")
    assert resp.status_code == 200
    body = resp.json()

    # "version" key must be present — a missing key means the UI's
    # fetchVersion() falls back to "unknown" in every bug report.
    assert "version" in body
    assert body["version"] == VERSION, (
        f"Expected version {VERSION!r} from omnigent.version.VERSION, got {body['version']!r}."
    )


def test_version_openapi_field_nullability(app: FastAPI) -> None:
    """API consumers can distinguish the required package version from a missing bundle."""
    schema = app.openapi()
    response = schema["paths"]["/api/version"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    model = schema["components"]["schemas"][response["$ref"].rsplit("/", 1)[1]]
    properties = model["properties"]
    assert {"version", "webapp_build_id"} <= set(model["required"])
    assert properties["version"]["type"] == "string"
    assert "anyOf" not in properties["version"]
    assert {item["type"] for item in properties["webapp_build_id"]["anyOf"]} == {
        "string",
        "null",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("bundle", ["present", "missing", "unreadable"])
async def test_version_snapshots_webapp_build_id(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bundle: str
) -> None:
    """The fingerprint hashes exact built bytes once, and tolerates API-only installs."""
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.version import VERSION

    dist = tmp_path / "web-ui"
    dist.mkdir()
    index = dist / "index.html"
    content = b'<html><script src="/assets/app-first.js"></script></html>\r\n'
    if bundle == "present":
        index.write_bytes(content)
    elif bundle == "unreadable":
        index.mkdir()
    monkeypatch.setattr(server_app, "_WEB_UI_DIST", dist)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))

    def make_app() -> FastAPI:
        return server_app.create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifact_store,
            agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        )

    app = make_app()
    expected = hashlib.sha256(content).hexdigest() if bundle == "present" else None
    if bundle == "unreadable":
        index.rmdir()
    changed = b'<html><script src="/assets/app-second.js"></script></html>'
    index.write_bytes(changed)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        for _ in range(2):
            response = await c.get("/api/version")
            assert response.status_code == 200
            assert response.json() == {"version": VERSION, "webapp_build_id": expected}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app()), base_url="http://test"
    ) as c:
        response = await c.get("/api/version")
        assert response.json() == {
            "version": VERSION,
            "webapp_build_id": hashlib.sha256(changed).hexdigest(),
        }


@pytest.mark.asyncio
async def test_well_known_manifest_shape(client: httpx.AsyncClient) -> None:
    """GET /.well-known/omnigent.json returns the version manifest.

    The desktop shell reads this BEFORE loading the SPA to decide how to open a
    window, so the envelope keys are a contract: every one asserted here is a
    key a shipped shell may branch on.
    """
    from omnigent.version import VERSION

    resp = await client.get("/.well-known/omnigent.json")
    assert resp.status_code == 200
    # JSON, not the SPA's index.html — see the not-swallowed test below.
    assert resp.headers["content-type"].startswith("application/json")
    body = resp.json()

    assert body["manifest_version"] == server_app.WELL_KNOWN_MANIFEST_VERSION
    # An int, so clients can compare with >= rather than parsing a string.
    assert isinstance(body["manifest_version"], int)
    # Same source of truth as /api/version and /v1/info.server_version, so a
    # client never sees three different answers for one server.
    assert body["server_version"] == VERSION
    # Present-but-null: clients rely on the key existing, and null is the
    # "no floor" path every shipped shell must accept.
    assert "min_desktop_version" in body
    assert body["min_desktop_version"] is None
    # Tells the shell where server-driven chrome lives, so it need not infer
    # placement from the version number.
    assert body["ui"]["server_picker"] == "sidebar"
    # This fixture runs without an auth provider, so there is nothing to sign in to,
    # and no native app redirect is advertised outside OIDC.
    assert body["auth"] == {"mode": "none", "session_cookie": None, "native_redirect_uris": None}
    # Present-but-null when the operator names nothing.
    assert "server_name" in body
    assert body["server_name"] is None


@pytest.mark.asyncio
async def test_well_known_manifest_is_unauthed(client: httpx.AsyncClient) -> None:
    """The manifest is readable without a session cookie.

    The shell consults it before the app loads — i.e. before any login could
    have happened — so an auth gate here would defeat its purpose entirely.
    """
    resp = await client.get("/.well-known/omnigent.json", headers={"Cookie": ""})
    assert resp.status_code == 200
    assert resp.json()["manifest_version"] >= 1


def test_well_known_prefix_is_not_spa_fallback() -> None:
    """An unmatched /.well-known/* path must 404, never fall back to the SPA.

    The web UI is mounted at "/" and serves ``index.html`` for unmatched paths
    so client routes survive a refresh. Without ``.well-known`` on the API
    allowlist, a shell probing an OLDER server (which has no manifest route)
    would receive ``200 text/html`` and could parse the SPA shell as a
    manifest. The 404 is what makes "no manifest" detectable, and therefore
    what makes the pre-manifest fallback path work at all.
    """
    assert server_app._is_web_ui_api_fallback_path(".well-known/omnigent.json")
    assert server_app._is_web_ui_api_fallback_path(".well-known/anything-else")
    # Sanity: a real client route still falls through to index.html.
    assert not server_app._is_web_ui_api_fallback_path("c/conv_abc123")


class _StubWebSocket:
    """
    Minimal real ``WebSocketLike`` for registering a runner tunnel.

    The tunnel registry only stores this object; ``_bulk_session_liveness``
    reads tunnel presence via ``TunnelRegistry.get(...) is not None`` and
    never sends or receives on it. A real class (not ``MagicMock``) is
    used so any unexpected I/O call raises loudly rather than silently
    succeeding — but in this test the socket is never driven.
    """

    async def send_text(self, data: str) -> None:
        """Unused — the liveness path never sends. Fails loud if reached."""
        raise AssertionError("the liveness test must not send on the tunnel socket")

    async def receive_text(self) -> str:
        """Unused — the liveness path never receives. Fails loud if reached."""
        raise AssertionError("the liveness test must not receive on the tunnel socket")


def _register_live_runner(app: FastAPI, runner_id: str) -> None:
    """
    Register a live runner tunnel on the app's registry.

    Mirrors what the runner-tunnel WS route does on connect: it adds a
    :class:`RunnerSession` to ``app.state.tunnel_registry`` so
    ``_bulk_session_liveness`` reads the runner as up
    (``runner_online=True``). Uses the registry's real ``register`` API
    with a minimal real WS stub and a real :class:`HelloFrame`.

    :param app: The FastAPI app returned by ``create_app`` (carries the
        registry on ``app.state.tunnel_registry``).
    :param runner_id: Runner id to register, e.g. ``"rnr_live"``.
    """
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame

    app.state.tunnel_registry.register(
        runner_id,
        _StubWebSocket(),
        HelloFrame(runner_version="0.0.0-test", frame_protocol_version=1),
    )


@dataclass(frozen=True)
class _LivenessApp:
    """
    A wired app plus the store that seeds its conversations.

    :param app: The FastAPI app to drive ``/health`` against.
    :param conversation_store: The store used to seed conversations the
        liveness lookups read.
    """

    app: FastAPI
    conversation_store: SqlAlchemyConversationStore


def _build_liveness_app(
    db_uri: str,
    tmp_path: Path,
) -> _LivenessApp:
    """
    Build a real app + conversation store wired for liveness tests.

    :param db_uri: SQLite URI for the shared test db (the ``db_uri``
        fixture).
    :param tmp_path: Per-test temp dir for artifacts and cache.
    :returns: A :class:`_LivenessApp` carrying the app to drive
        ``/health`` against and the store to seed conversations in.
    """
    from omnigent.server.app import create_app
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    # Online host so a host-bound session reports host_online=True.
    host_store.upsert_on_connect("2fd786c75c03cfbbec099a6820c08b62", "laptop", "alice@example.com")
    # A host that EXISTS (so the conversations.host_id FK is satisfied) but
    # is offline, for the runner-down + host-offline state.
    host_store.upsert_on_connect(
        "3d9665477127e41f42de3f4109418173", "old-laptop", "alice@example.com"
    )
    host_store.set_offline("3d9665477127e41f42de3f4109418173")

    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        host_store=host_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    return _LivenessApp(app=app, conversation_store=conversation_store)


@pytest.mark.asyncio
async def test_health_batch_reports_strict_runner_and_host_liveness(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``GET /health?session_ids=`` reports the strict 4-state liveness
    matrix, with both ``runner_online`` and ``host_online`` per session.

    Exercises the batched online-dot path the sidebar polls every 1-2s
    through the public ``/health`` endpoint, which routes to
    ``_bulk_session_liveness``. The four states the open-session view
    must distinguish:

    (a) runner tunnel up  → runner_online True;
    (b) runner down + host online → runner_online False, host_online True
        (the runner-down-but-host-can-relaunch state — strict
        ``runner_online`` does NOT fold in host optimism);
    (c) runner down + host offline → runner_online False,
        host_online False;
    (d) no host_id, runner down → runner_online False, host_online None.

    Also pins that a deliberately-stopped session is NOT special-cased
    (the stopped marker is retired in this workstream): it reads purely
    by tunnel/host state, same as any other host-bound session.
    """
    wired = _build_liveness_app(db_uri, tmp_path)
    app = wired.app
    conversation_store = wired.conversation_store

    # (a) runner tunnel up: bind a runner and register its tunnel.
    runner_up = conversation_store.create_conversation(runner_id="rnr_live")
    _register_live_runner(app, "rnr_live")
    # (b) runner bound but tunnel NOT registered, host online.
    runner_down_host_up = conversation_store.create_conversation(
        runner_id="rnr_dead", host_id="2fd786c75c03cfbbec099a6820c08b62", workspace="/tmp/ws"
    )
    # (c) runner bound but tunnel down, host offline (unknown host id).
    runner_down_host_down = conversation_store.create_conversation(
        runner_id="rnr_dead2", host_id="3d9665477127e41f42de3f4109418173", workspace="/tmp/ws"
    )
    # (d) runner bound but tunnel down, NO host binding.
    runner_down_no_host = conversation_store.create_conversation(runner_id="rnr_dead3")
    # A stopped, host-bound session with a dead runner must read by
    # tunnel/host state only — the stopped marker is no longer consulted by
    # liveness. Bind a (down) runner so this isn't the no-runner terminal.
    stopped = conversation_store.create_conversation(
        runner_id="rnr_dead4", host_id="2fd786c75c03cfbbec099a6820c08b62", workspace="/tmp/ws"
    )
    conversation_store.set_labels(stopped.id, {"omnigent.stopped": "true"})

    ids = ",".join(
        [
            runner_up.id,
            runner_down_host_up.id,
            runner_down_host_down.id,
            runner_down_no_host.id,
            stopped.id,
            "fee171f70cf25c4cff8203046e727fd4",
        ]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        # Guard pool round trips that response-only liveness checks cannot detect.
        with (
            meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter,
            recorded_statements(db_uri) as statements,
        ):
            resp = await c.get(f"/health?session_ids={ids}")
        selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        print(f"health: {len(selects)} SELECTs, {meter.checkouts} checkouts")
        assert meter.checkouts == 1, (len(selects), meter.checkouts)
        assert len(selects) == 3

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    sessions = body["sessions"]

    # host_version is None for every row here: the hosts are seeded in the
    # host_store (DB) for the online gate but have no live tunnel in the
    # in-memory host_registry, which is the only source of the version (the
    # cross-replica / DB-only degradation path). The live-registry path is
    # covered by test_health_reports_host_version_from_live_registry.
    #
    # (a) Live runner tunnel ⇒ reachable. host_online None (no host_id).
    # A failure here means the strict _runner_up check stopped reading the
    # tunnel registry, or the registration path changed.
    assert sessions[runner_up.id] == {
        "runner_online": True,
        "host_online": None,
        "host_version": None,
    }
    # (b) Dead runner, live host: strict runner_online is False (no
    # host-relaunch optimism), but host_online surfaces the live host so
    # the open view can offer "send a message to wake the runner". A True
    # runner_online here would be the old conflated behavior regressing.
    assert sessions[runner_down_host_up.id] == {
        "runner_online": False,
        "host_online": True,
        "host_version": None,
    }
    # (c) Dead runner, offline host ⇒ both False.
    assert sessions[runner_down_host_down.id] == {
        "runner_online": False,
        "host_online": False,
        "host_version": None,
    }
    # (d) Dead runner, no host ⇒ runner_online False, host_online None.
    assert sessions[runner_down_no_host.id] == {
        "runner_online": False,
        "host_online": None,
        "host_version": None,
    }
    # Stopped + live host: NOT special-cased — reads exactly like (b). If
    # this regressed to False/True-with-stopped-collapse, the stopped marker
    # would still be leaking into liveness (it must not — WS-S2 retires it).
    assert sessions[stopped.id] == {
        "runner_online": False,
        "host_online": True,
        "host_version": None,
    }
    # Unknown id (no conversation row) ⇒ reachable, no host.
    assert sessions["fee171f70cf25c4cff8203046e727fd4"] == {
        "runner_online": True,
        "host_online": None,
        "host_version": None,
    }


@pytest.mark.asyncio
async def test_health_polls_share_connectivity_reads_until_the_ttl(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import health_liveness_cache

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        health_liveness_cache, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    wired = _build_liveness_app(db_uri, tmp_path)
    conversation = wired.conversation_store.create_conversation(runner_id="runner_live")
    transport = httpx.ASGITransport(app=wired.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with recorded_statements(db_uri) as statements:
            first = await client.get("/health", params={"session_ids": conversation.id})
            _register_live_runner(wired.app, "runner_live")
            clock.now += 1.9
            second = await client.get("/health", params={"session_ids": conversation.id})
        connectivity_reads = [
            sql for sql in statements if "omnigent_conversation_metadata.runner_last_seen" in sql
        ]
        assert len(connectivity_reads) == 1
        assert first.status_code == second.status_code == 200
        assert first.json()["sessions"][conversation.id]["runner_online"] is False
        assert second.json()["sessions"][conversation.id]["runner_online"] is True
        clock.now += 0.1
        with recorded_statements(db_uri) as statements:
            third = await client.get("/health", params={"session_ids": conversation.id})
        assert third.status_code == 200
        assert (
            sum("omnigent_conversation_metadata.runner_last_seen" in sql for sql in statements)
            == 1
        )


@pytest.mark.asyncio
async def test_health_single_session_reports_both_liveness_fields(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    ``GET /health?session_id=`` returns a single ``session`` object that
    carries the id plus both ``runner_online`` and ``host_online``.

    Guards the single-id branch of the endpoint (distinct from the
    ``session_ids`` batch branch) so a client probing one session still
    gets the host-vs-runner split the open view needs.
    """
    wired = _build_liveness_app(db_uri, tmp_path)
    # Dead runner on a live host: the runner-down-but-host-alive state.
    conv = wired.conversation_store.create_conversation(
        runner_id="rnr_dead", host_id="2fd786c75c03cfbbec099a6820c08b62", workspace="/tmp/ws"
    )
    app = wired.app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get(f"/health?session_id={conv.id}")

    assert resp.status_code == 200
    body = resp.json()
    # The single object echoes the id and the liveness fields — strict
    # runner_online False with host_online True. host_version is None: the
    # host is online in the DB store but has no live tunnel in the in-memory
    # registry the version is read from. A missing host_online/host_version
    # key would mean the single-id branch wasn't updated with the batch one.
    assert body["session"] == {
        "id": conv.id,
        "runner_online": False,
        "host_online": True,
        "host_version": None,
    }


@pytest.mark.asyncio
async def test_health_reports_host_version_from_live_registry(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    ``GET /health`` surfaces the bound host's version when that host has a
    live tunnel on this replica.

    ``host_version`` is read from the in-memory host registry (the host's
    ``host.hello`` frame), not the hosts table — so a session bound to a
    host with a live local tunnel reports that host's version, which the
    session info popover renders next to the server version. This is the
    non-``None`` counterpart to the DB-only rows in the batch test.
    """
    from omnigent.host.frames import HostHelloFrame

    wired = _build_liveness_app(db_uri, tmp_path)
    app = wired.app
    # host_live is already online in the host_store (DB) via the builder;
    # registering it in the in-memory registry is what carries the version.
    app.state.host_registry.register(
        "2fd786c75c03cfbbec099a6820c08b62",
        _StubWebSocket(),
        HostHelloFrame(version="9.9.9-test", frame_protocol_version=1, name="laptop"),
        "alice@example.com",
    )
    conv = wired.conversation_store.create_conversation(
        runner_id="rnr_dead", host_id="2fd786c75c03cfbbec099a6820c08b62", workspace="/tmp/ws"
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get(f"/health?session_id={conv.id}")

    assert resp.status_code == 200
    # host_online True (DB store) AND host_version from the live registry.
    assert resp.json()["session"] == {
        "id": conv.id,
        "runner_online": False,
        "host_online": True,
        "host_version": "9.9.9-test",
    }


@pytest.mark.asyncio
async def test_info_includes_server_version(
    client: httpx.AsyncClient,
) -> None:
    """
    ``GET /v1/info`` includes ``server_version`` — the shared ``VERSION``
    constant (same source as ``/api/version``) — so the web UI can show it
    in the session info popover's version footer without a second fetch.
    """
    from omnigent.version import VERSION

    resp = await client.get("/v1/info")
    assert resp.status_code == 200
    body = resp.json()
    # Matches the source-of-truth constant, not importlib.metadata: the latter
    # is a frozen build-time snapshot that can drift from VERSION in a stale
    # editable or "source"-placeholder install.
    assert body["server_version"] == VERSION
    assert body["comment_anchor_metadata"] is True


def _branding_png(color: tuple[int, int, int, int]) -> bytes:
    output = BytesIO()
    Image.new("RGBA", (2, 2), color).save(output, format="PNG")
    return output.getvalue()


def _build_branding_app(
    db_uri: str,
    tmp_path: Path,
    label: str,
    *,
    server_config: dict[str, object] | None = None,
    **create_app_kwargs: Any,
) -> FastAPI:
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    artifact_store = LocalArtifactStore(str(tmp_path / f"artifacts-{label}"))
    return server_app.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / f"cache-{label}",
        ),
        server_config=server_config,
        **create_app_kwargs,
    )


@pytest.mark.asyncio
async def test_info_harness_install_gate_overrides_feature_snapshot(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Static and callable gates keep both info fields synchronized."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "harness_install,sidebar_owner_filter_all_default")
    env_app = _build_branding_app(db_uri, tmp_path, "install-env")
    static_off_app = _build_branding_app(
        db_uri,
        tmp_path,
        "install-off",
        harness_install=False,
        sidebar_owner_filter_all_default=False,
    )
    monkeypatch.setenv("OMNIGENT_FEATURES", "")
    static_on_app = _build_branding_app(
        db_uri,
        tmp_path,
        "install-on",
        harness_install=True,
    )
    values = iter([False, True])
    default_all = False
    callable_app = _build_branding_app(
        db_uri,
        tmp_path,
        "install-callable",
        harness_install=lambda: next(values),
        sidebar_owner_filter_all_default=lambda: default_all,
    )

    async def info(app: FastAPI) -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return (await client.get("/v1/info")).json()

    env_info = await info(env_app)
    assert env_info["features"]["sidebar_owner_filter_all_default"] is True
    assert env_info["features"]["harness_install"] is True
    assert env_info["harness_install_enabled"] is True

    off_info = await info(static_off_app)
    assert off_info["features"]["sidebar_owner_filter_all_default"] is False
    assert off_info["features"]["harness_install"] is False
    assert off_info["harness_install_enabled"] is False
    assert off_info["installable_harnesses"] == []

    on_info = await info(static_on_app)
    assert on_info["features"]["sidebar_owner_filter_all_default"] is False
    assert on_info["features"]["harness_install"] is True
    assert on_info["harness_install_enabled"] is True

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=callable_app), base_url="http://test"
    ) as client:
        first = (await client.get("/v1/info")).json()
        default_all = True
        second = (await client.get("/v1/info")).json()
    assert first["features"]["sidebar_owner_filter_all_default"] is False
    assert second["features"]["sidebar_owner_filter_all_default"] is True
    assert first["features"]["harness_install"] is first["harness_install_enabled"] is False
    assert second["features"]["harness_install"] is second["harness_install_enabled"] is True
    assert second["installable_harnesses"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_config", "create_app_kwargs", "expected"),
    [
        (
            {},
            {},
            {
                "extensions": [
                    ".db",
                    ".docx",
                    ".mov",
                    ".mp4",
                    ".pptx",
                    ".sqlite",
                    ".sqlite3",
                    ".webm",
                    ".xlsx",
                    ".zip",
                ],
                "all_types": False,
            },
        ),
        (
            {"filesystem_attachment_allowed_extensions": [".gz"]},
            {},
            {"extensions": [".gz"], "all_types": False},
        ),
        # A deployment-supplied value or callable takes precedence over the config file.
        (
            {"filesystem_attachment_allowed_extensions": [".gz"]},
            {"filesystem_attachment_allowed_extensions": [".har"]},
            {"extensions": [".har"], "all_types": False},
        ),
        (
            {"filesystem_attachment_allowed_extensions": [".gz"]},
            {"filesystem_attachment_allowed_extensions": lambda: ["*"]},
            {
                "extensions": [
                    ".db",
                    ".docx",
                    ".mov",
                    ".mp4",
                    ".pptx",
                    ".sqlite",
                    ".sqlite3",
                    ".webm",
                    ".xlsx",
                    ".zip",
                ],
                "all_types": True,
            },
        ),
    ],
)
async def test_info_reports_the_filesystem_attachment_policy(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    server_config: dict[str, object],
    create_app_kwargs: dict[str, Any],
    expected: dict[str, object],
) -> None:
    """Clients read which uploads become files from /v1/info."""
    app = _build_branding_app(
        db_uri,
        tmp_path,
        "attachments",
        server_config=server_config,
        **create_app_kwargs,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        info = (await client.get("/v1/info")).json()

    assert info["filesystem_attachments"] == expected


async def test_info_evaluates_a_callable_policy_per_request(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """A callable policy can change while the server runs, e.g. behind a feature flag."""
    policies = iter([[".gz"], ["*"]])
    app = _build_branding_app(
        db_uri,
        tmp_path,
        "attachments",
        filesystem_attachment_allowed_extensions=lambda: next(policies),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = (await client.get("/v1/info")).json()["filesystem_attachments"]
        second = (await client.get("/v1/info")).json()["filesystem_attachments"]

    assert first == {"extensions": [".gz"], "all_types": False}
    assert second["all_types"] is True


@pytest.mark.asyncio
async def test_automation_trigger_poll_minutes_are_advertised(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app = _build_branding_app(
        db_uri,
        tmp_path,
        "trigger-polling",
        server_config={"automation_trigger_poll_minutes": 240},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1/info")
    assert response.status_code == 200
    assert response.json()["automation_trigger_poll_minutes"] == 240


def test_session_title_instructions_are_wired_into_coordinator(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    app = _build_branding_app(
        db_uri,
        tmp_path,
        "custom-titles",
        server_config={"session_title_instructions": "Prefix titles with the current date."},
    )

    assert (
        app.state.background_title_coordinator._additional_instructions
        == "Prefix titles with the current date."
    )


@pytest.mark.asyncio
async def test_branding_logo_route_serves_only_validated_asset_pre_auth(
    db_uri: str,
    runtime_init: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("branding:\n  logo: logo.png\n")
    assets = tmp_path / "branding-assets"
    assets.mkdir()
    payload = _branding_png((25, 100, 200, 255))
    (assets / "logo.png").write_bytes(payload)
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))

    app = _build_branding_app(db_uri, tmp_path, "pre-auth")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1/branding/logo/main", headers={"Cookie": ""})

    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"].startswith("image/png")
    assert response.headers["x-content-type-options"] == "nosniff"


def test_the_configs_read_only_code_hosts_reach_the_session_routes(
    db_uri: str, runtime_init: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    received: list[object] = []
    real_router = server_app.create_sessions_router

    def recording_router(*args: Any, **kwargs: Any) -> Any:
        received.append(kwargs.get("read_only_code_hosts"))
        return real_router(*args, **kwargs)

    monkeypatch.setattr(server_app, "create_sessions_router", recording_router)

    _build_branding_app(
        db_uri,
        tmp_path,
        "read-only-hosts",
        server_config={"read_only_code_hosts": [" *.Code.Example.com "]},
    )

    assert received == [("*.code.example.com",)]


@pytest.mark.asyncio
async def test_branding_snapshot_performs_no_request_time_io_or_decode(
    db_uri: str,
    runtime_init: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from omnigent.server import server_config as server_config_module

    config = tmp_path / "config.yaml"
    config.write_text(
        "branding:\n"
        "  app_name: Acme\n"
        "  logo:\n"
        "    main: logo.png\n"
        "    loading: ./logo.png\n"
        "    favicon: logo.png\n"
    )
    assets = tmp_path / "branding-assets"
    assets.mkdir()
    logo = assets / "logo.png"
    payload = _branding_png((25, 100, 200, 255))
    logo.write_bytes(payload)
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))

    config_loads = 0
    logo_reads = 0
    validations = 0
    pillow_opens = 0
    original_load = server_config_module.load_server_config
    original_read_bytes = Path.read_bytes
    original_validation = server_config_module._validated_image
    original_image_open = Image.open
    resolved_logo = logo.resolve()

    def _counted_load() -> dict[str, object]:
        nonlocal config_loads
        config_loads += 1
        return original_load()

    def _counted_read_bytes(path: Path) -> bytes:
        nonlocal logo_reads
        if path == resolved_logo:
            logo_reads += 1
        return original_read_bytes(path)

    def _counted_validation(
        path: Path,
    ) -> server_config_module.BrandingAsset | None:
        nonlocal validations
        validations += 1
        return original_validation(path)

    def _counted_image_open(*args: object, **kwargs: object) -> object:
        nonlocal pillow_opens
        pillow_opens += 1
        return original_image_open(*args, **kwargs)

    monkeypatch.setattr(server_config_module, "load_server_config", _counted_load)
    monkeypatch.setattr(Path, "read_bytes", _counted_read_bytes)
    monkeypatch.setattr(server_config_module, "_validated_image", _counted_validation)
    monkeypatch.setattr(Image, "open", _counted_image_open)

    app = _build_branding_app(db_uri, tmp_path, "no-request-io")
    startup_counts = (config_loads, logo_reads, validations, pillow_opens)
    assert startup_counts == (1, 1, 1, 2)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(
            *(
                client.get(path, headers={"Cookie": ""})
                for _ in range(8)
                for path in (
                    "/v1/info",
                    "/v1/branding/logo/main",
                    "/v1/branding/logo/loading",
                    "/v1/branding/logo/favicon",
                )
            )
        )

    assert all(response.status_code == 200 for response in responses)
    assert all(
        response.content == payload
        for response in responses
        if response.request.url.path.startswith("/v1/branding/logo/")
    )
    assert (config_loads, logo_reads, validations, pillow_opens) == startup_counts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("branding", "expected"),
    [
        ({"server_name": "  Acme Engineering  "}, "Acme Engineering"),
        ({"server_name": "   "}, None),
        # No fallback: the product name doesn't identify one deployment.
        ({"app_name": "Acme Agent"}, None),
    ],
)
async def test_well_known_manifest_server_name(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    branding: dict[str, object],
    expected: str | None,
) -> None:
    app = _build_branding_app(
        db_uri, tmp_path, "server-name", server_config={"branding": branding}
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        manifest = (await client.get("/.well-known/omnigent.json")).json()
        info_branding = (await client.get("/v1/info")).json()["branding"]

    assert manifest["server_name"] == expected
    # The /v1/info branding block is unchanged; the name lives in the manifest.
    assert "server_name" not in info_branding


@pytest.mark.asyncio
async def test_branding_snapshot_is_immutable_and_isolated_per_app(
    db_uri: str,
    runtime_init: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    first_config = first_dir / "config.yaml"
    first_config.write_text("branding:\n  app_name: First\n  logo: logo.png\n")
    first_assets = first_dir / "branding-assets"
    first_assets.mkdir()
    first_logo = first_assets / "logo.png"
    first_payload = _branding_png((25, 100, 200, 255))
    first_logo.write_bytes(first_payload)
    monkeypatch.setenv("OMNIGENT_CONFIG", str(first_config))
    first_app = _build_branding_app(db_uri, tmp_path, "first")

    updated_payload = _branding_png((200, 100, 25, 255))
    first_config.write_text("branding:\n  app_name: Updated\n  logo: logo.png\n")
    first_logo.write_bytes(updated_payload)

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second_config = second_dir / "config.yaml"
    second_config.write_text("branding:\n  app_name: Second\n  logo: logo.png\n")
    second_assets = second_dir / "branding-assets"
    second_assets.mkdir()
    second_payload = _branding_png((100, 25, 200, 255))
    (second_assets / "logo.png").write_bytes(second_payload)
    monkeypatch.setenv("OMNIGENT_CONFIG", str(second_config))
    second_app = _build_branding_app(db_uri, tmp_path, "second")

    monkeypatch.setenv("OMNIGENT_CONFIG", str(first_config))
    recreated_app = _build_branding_app(db_uri, tmp_path, "recreated")

    async def _branding(app: FastAPI) -> tuple[dict[str, object], bytes]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            info = (await client.get("/v1/info")).json()["branding"]
            logo_response = await client.get("/v1/branding/logo/main")
        assert logo_response.status_code == 200
        return info, logo_response.content

    first, second, recreated = await asyncio.gather(
        _branding(first_app),
        _branding(second_app),
        _branding(recreated_app),
    )

    assert first[0]["app_name"] == "First"
    assert first[1] == first_payload
    assert second[0]["app_name"] == "Second"
    assert second[1] == second_payload
    assert recreated[0]["app_name"] == "Updated"
    assert recreated[1] == updated_payload


@pytest.mark.asyncio
async def test_branding_missing_at_startup_remains_missing_until_app_recreation(
    db_uri: str,
    runtime_init: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("branding:\n  logo: logo.png\n")
    assets = tmp_path / "branding-assets"
    assets.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    missing_app = _build_branding_app(db_uri, tmp_path, "missing")

    payload = _branding_png((25, 100, 200, 255))
    (assets / "logo.png").write_bytes(payload)
    recreated_app = _build_branding_app(db_uri, tmp_path, "now-present")

    missing_transport = httpx.ASGITransport(app=missing_app)
    async with httpx.AsyncClient(
        transport=missing_transport, base_url="http://test"
    ) as missing_client:
        missing_info = (await missing_client.get("/v1/info")).json()["branding"]
        missing_logo = await missing_client.get("/v1/branding/logo/main")

    recreated_transport = httpx.ASGITransport(app=recreated_app)
    async with httpx.AsyncClient(
        transport=recreated_transport, base_url="http://test"
    ) as recreated_client:
        recreated_info = (await recreated_client.get("/v1/info")).json()["branding"]
        recreated_logo = await recreated_client.get("/v1/branding/logo/main")

    assert missing_info["logos"]["main"] is None
    assert missing_logo.status_code == 404
    assert recreated_info["logos"]["main"] == "/v1/branding/logo/main"
    assert recreated_logo.status_code == 200
    assert recreated_logo.content == payload


@pytest.mark.asyncio
async def test_branding_openapi_declares_binary_images_and_typed_info(
    client: httpx.AsyncClient,
) -> None:
    schema = (await client.get("/openapi.json")).json()
    logo_response = schema["paths"]["/v1/branding/logo/{variant}"]["get"]["responses"]["200"]
    assert set(logo_response["content"]) == {
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/x-icon",
    }
    assert logo_response["content"]["image/png"]["schema"] == {
        "type": "string",
        "format": "binary",
    }

    info_schema = schema["paths"]["/v1/info"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert info_schema["$ref"].endswith("/ServerInfoResponse")
    properties = schema["components"]["schemas"]["ServerInfoResponse"]["properties"]
    assert properties["branding"]["$ref"].endswith("/BrandingInfo")
    assert properties["accounts_enabled"]["type"] == "boolean"


@pytest.mark.asyncio
async def test_health_bare_returns_status_ok(db_uri: str, tmp_path: Path) -> None:
    """
    ``GET /health`` with no session params still returns the bare
    ``{"status": "ok"}`` — the liveness rearchitecture must not break the
    plain health-check integrations that parse this exact shape.
    """
    app = _build_liveness_app(db_uri, tmp_path).app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/health")
    assert resp.status_code == 200
    # Exact shape — no session/sessions keys leak in when none were asked for.
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_health_unbound_fork_of_coding_session_reads_offline(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    An unbound fork of a coding session reads offline; a chat fork online.

    Both sessions are unbound (no runner, no host) — the case that
    previously short-circuited to "online" unconditionally. The
    fork-source label (set when the source had a workspace) flips that:

    - a fork carrying ``omnigent.fork.source_id`` reads offline, so the
      first message routes into the directory picker instead of dropping
      against a runner that can't start;
    - a fork without it (chat-only source, CUJ 2) stays online and
      resumes in-process like a brand-new chat session.

    This is the regression guard for the ``needs_workspace`` branch of
    ``_bulk_runner_online``: if that branch reverts to ``True`` for all
    unbound sessions, the coding-fork assertion fails.
    """
    from omnigent.server.app import create_app
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))

    # Unbound forks: no runner_id, no host_id. The label is the only
    # difference between them.
    coding_fork = conversation_store.create_conversation()
    conversation_store.set_labels(
        coding_fork.id, {"omnigent.fork.source_id": "e9f8f58523cec9a57d3bdf93be543e8c"}
    )
    chat_fork = conversation_store.create_conversation()

    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        host_store=host_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    ids = f"{coding_fork.id},{chat_fork.id}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get(f"/health?session_ids={ids}")

    assert resp.status_code == 200
    sessions = resp.json()["sessions"]
    # needs_workspace fork → offline. A True here means the unbound
    # branch ignored the flag (the pre-fix behavior).
    assert sessions[coding_fork.id]["runner_online"] is False
    # Chat-only fork → still reachable in-process.
    assert sessions[chat_fork.id]["runner_online"] is True


def test_generic_credentials_route_does_not_shadow_detected(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """The generic ``/hosts/{id}/credentials/{provider}`` route must not shadow
    the literal ``/hosts/{id}/credentials/detected`` owned by ``create_hosts_router``.

    Regression guard for the mount order: the credentials router carries a
    ``{provider}`` path param, and Starlette matches routes in registration order
    with no literal-over-parameter priority. If the credentials router is
    registered before the hosts router, ``…/credentials/detected`` resolves to the
    generic handler and the credential-adoption endpoint breaks.
    """
    from starlette.routing import Match

    from omnigent.server.app import create_app
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        host_store=HostStore(db_uri),
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )

    def endpoint_for(path: str) -> str | None:
        # Flatten fastapi 0.162's included-router markers so registration order
        # across routers still decides which endpoint a literal path resolves to.
        scope = {"type": "http", "method": "GET", "path": path}
        for route in iter_effective_routes(app.router.routes):
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return getattr(getattr(route, "endpoint", None), "__name__", None)
        return None

    # The literal wins over the generic {provider} param, and github still routes
    # to the generic broker handler.
    assert endpoint_for("/v1/hosts/h1/credentials/detected") == "detect_host_credentials"
    assert endpoint_for("/v1/hosts/h1/credentials/github") == "host_credential"


_PROFILE_SETUP_JSON = '{"setup_start_url": "https://sso.example.com/start"}'
_EXPLICIT_START_URL = "https://explicit.example.com/start"


@pytest.mark.parametrize(
    ("features", "env_value", "explicit", "expected"),
    [
        ("chrome_browser", _PROFILE_SETUP_JSON, False, "https://sso.example.com/start"),
        ("chrome_browser", None, False, None),
        ("chrome_browser", "{not json", False, None),
        ("", _PROFILE_SETUP_JSON, False, None),
        ("chrome_browser", _PROFILE_SETUP_JSON, True, _EXPLICIT_START_URL),
        ("", _PROFILE_SETUP_JSON, True, None),
    ],
    ids=[
        "env-fallback",
        "unset",
        "invalid",
        "feature-off",
        "explicit-wins",
        "explicit-feature-off",
    ],
)
def test_create_app_sends_the_env_chrome_profile_setup_only_while_the_feature_is_on(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    features: str,
    env_value: str | None,
    explicit: bool,
    expected: str | None,
) -> None:
    """An explicit setting wins over the server's env var; feature off sends nothing."""
    from omnigent.runner.chrome_browser_profile import (
        ChromeBrowserProfileSetup,
        parse_profile_setup,
    )
    from omnigent.server.app import create_app
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.routes import host_tunnel
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    parse_profile_setup.cache_clear()
    if env_value is None:
        monkeypatch.delenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", env_value)
    sent: list[object] = []
    build_router = host_tunnel.create_host_tunnel_router

    def _capture(*args: Any, **kwargs: Any) -> Any:
        sent.append(kwargs.get("chrome_profile_setup"))
        return build_router(*args, **kwargs)

    monkeypatch.setattr(host_tunnel, "create_host_tunnel_router", _capture)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        host_store=HostStore(db_uri),
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        chrome_browser_profile_setup=(
            ChromeBrowserProfileSetup(setup_start_url=_EXPLICIT_START_URL) if explicit else None
        ),
    )

    assert len(sent) == 1
    assert getattr(sent[0], "setup_start_url", None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "chrome_browser"], ids=["off", "on"])
async def test_create_app_mounts_the_chrome_browser_routes_and_says_when_theyre_off(
    db_uri: str, tmp_path: Path, features: str
) -> None:
    """Always mounted, so a server with the feature off says so instead of a bare 404."""
    from httpx import ASGITransport, AsyncClient

    from omnigent.server.app import create_app
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.routes.chrome_browser_setup import CHROME_BROWSER_TURNED_OFF
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        host_store=HostStore(db_uri),
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
    )
    path = "/v1/hosts/0123456789abcdef0123456789abcdef/chrome_browser/host_chrome"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path)

    message = (response.json().get("error") or {}).get("message")
    if features:
        # On: the route runs, and answers for the unknown host itself.
        assert (response.status_code, response.json()) == (404, {"detail": "host not found"})
    else:
        assert (response.status_code, message) == (404, CHROME_BROWSER_TURNED_OFF)


@pytest.mark.asyncio
async def test_health_unbound_imported_session_reads_offline(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    An unbound imported transcript reads offline; a plain session online.

    Both are unbound (no runner, no host). The ``omnigent.import.source``
    label is the difference: an import has no live executor anywhere, so it
    must launch a runner on a host first and reads ``runner_online: false``
    (routing the open view to the resume picker). A plain unbound session
    resumes in-process and stays online. Regression guard for the
    ``imported`` branch of ``_bulk_session_liveness``.
    """
    from omnigent.server.app import create_app
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    conversation_store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))

    imported = conversation_store.create_conversation()
    conversation_store.set_labels(imported.id, {"omnigent.import.source": "claude"})
    plain = conversation_store.create_conversation()

    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        host_store=host_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )
    ids = f"{imported.id},{plain.id}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get(f"/health?session_ids={ids}")

    assert resp.status_code == 200
    sessions = resp.json()["sessions"]
    # Imported → offline (needs a host). A True here means the unbound branch
    # ignored the import marker (the pre-fix behavior).
    assert sessions[imported.id]["runner_online"] is False
    # Plain unbound session → reachable in-process.
    assert sessions[plain.id]["runner_online"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_sharded", "status", "code"),
    [(True, 400, "wrong_replica"), (None, 409, "conflict")],
)
async def test_host_route_for_live_host_on_another_replica(
    db_uri: str,
    tmp_path: Path,
    host_sharded: bool | None,
    status: int,
    code: str,
) -> None:
    """
    A live host absent from this replica is re-addressable only when sharded.

    The web client retries a host-keyed request without its routing key only
    on 400 ``wrong_replica``. A 409 on a sharded deployment leaves the new-chat
    model picker loading for a host that is online on another replica.
    ``None`` omits ``host_sharded`` to cover the constructor default.
    """
    from omnigent.server.app import create_app
    from omnigent.server.routes._host_launch import configure_host_sharding
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    host_id = "host_0123456789abcdef0123456789abcdef"
    host_store = HostStore(db_uri)
    # Online and freshly seen, but its tunnel never registered on this replica.
    host_store.upsert_on_connect(host_id, "laptop", "local")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    sharding = {} if host_sharded is None else {"host_sharded": host_sharded}
    try:
        app = create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifact_store,
            host_store=host_store,
            agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
            **sharding,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get(f"/v1/hosts/{host_id}/harnesses/claude-native/model-options")
    finally:
        configure_host_sharding(False)

    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code


_LIVE_HOST_ID = "0123456789abcdef0123456789abcdef"
_SLICE_KEY_HEADER = "X-Databricks-Omnigent-Slice-Key"
_RESEND_KEYED = f"resend with header {_SLICE_KEY_HEADER}: {_LIVE_HOST_ID}"
_RESEND_KEYLESS = (
    f"resend without the {_SLICE_KEY_HEADER} header or omnigent_slice_key query parameter"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "params", "resend_slice_key", "remedy"),
    [
        ({}, {}, _LIVE_HOST_ID, _RESEND_KEYED),
        (
            {_SLICE_KEY_HEADER: "fedcba9876543210fedcba9876543210"},
            {},
            _LIVE_HOST_ID,
            _RESEND_KEYED,
        ),
        # Ingress hashes the literal key; the host dials with the bare id.
        ({_SLICE_KEY_HEADER: f"host_{_LIVE_HOST_ID}"}, {}, _LIVE_HOST_ID, _RESEND_KEYED),
        ({_SLICE_KEY_HEADER: _LIVE_HOST_ID}, {}, None, _RESEND_KEYLESS),
        ({}, {"omnigent_slice_key": _LIVE_HOST_ID}, None, _RESEND_KEYLESS),
        # Like ingress, a non-empty header wins over the query fallback.
        (
            {_SLICE_KEY_HEADER: "fedcba9876543210fedcba9876543210"},
            {"omnigent_slice_key": _LIVE_HOST_ID},
            _LIVE_HOST_ID,
            _RESEND_KEYED,
        ),
        ({_SLICE_KEY_HEADER: ""}, {"omnigent_slice_key": _LIVE_HOST_ID}, None, _RESEND_KEYLESS),
    ],
    ids=[
        "keyless",
        "other_key",
        "legacy_prefixed_key",
        "host_key",
        "host_query_key",
        "other_header_over_host_query",
        "empty_header_host_query",
    ],
)
async def test_wrong_replica_names_the_slice_key_that_reaches_the_host(
    db_uri: str,
    tmp_path: Path,
    headers: dict[str, str],
    params: dict[str, str],
    resend_slice_key: str | None,
    remedy: str,
) -> None:
    """
    A wrong-replica 400 tells the client which slice key reaches the host.

    A keyless or differently keyed request must be resent keyed to the host; a
    request already keyed to the host must be resent keyless, because its tunnel
    dialed the default route.
    """
    from omnigent.server.app import create_app
    from omnigent.server.routes._host_launch import configure_host_sharding
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import create_test_agent

    host_store = HostStore(db_uri)
    # Online and freshly seen, but its tunnel never registered on this replica.
    host_store.upsert_on_connect(_LIVE_HOST_ID, "laptop", "local")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    try:
        app = create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifact_store,
            host_store=host_store,
            agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
            host_sharded=True,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            agent = await create_test_agent(c)
            responses = [
                await c.get(
                    f"/v1/hosts/{_LIVE_HOST_ID}/filesystem", headers=headers, params=params
                ),
                await c.post(
                    "/v1/sessions",
                    headers=headers,
                    params=params,
                    json={"agent_id": agent["id"], "host_id": _LIVE_HOST_ID, "workspace": "/work"},
                ),
            ]
    finally:
        configure_host_sharding(False)

    for resp in responses:
        assert resp.status_code == 400, resp.text
        error = resp.json()["error"]
        assert error["code"] == "wrong_replica"
        assert error["slice_key_header"] == _SLICE_KEY_HEADER
        assert error["slice_key"] == resend_slice_key
        assert error["message"].endswith(remedy), error["message"]


@dataclass(frozen=True)
class _SeedStores:
    """
    The three stores the default-agent seeders take.

    :param agent_store: Store the seeder writes the agent row into.
    :param artifact_store: Store the seeder writes the bundle blob into.
    :param agent_cache: Cache the seeder evicts after registering.
    """

    agent_store: SqlAlchemyAgentStore
    artifact_store: LocalArtifactStore
    agent_cache: AgentCache


@pytest.fixture()
def seed_stores(tmp_path: Path, db_uri: str) -> _SeedStores:
    """
    Real stores wired for the default-agent seeders, backed by the
    shared test SQLite db and a per-test temp artifact dir.

    :param tmp_path: Per-test temp dir for the artifact store and cache.
    :param db_uri: SQLite URI for the agent store (the ``db_uri``
        fixture), e.g. ``"sqlite:////tmp/.../test.db"``.
    :returns: The bundled stores as a :class:`_SeedStores`.
    """
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return _SeedStores(
        agent_store=SqlAlchemyAgentStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
    )


@pytest.fixture()
def polly_src_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    A writable copy of the packaged polly bundle, wired as the seed
    source.

    The seeder reads from ``server_app._POLLY_BUNDLE_SOURCE`` (a
    read-only path inside the install). Tests that need to mutate the
    spec (change the subtitle) or its file mtimes (simulate a wheel
    reinstall) copy it here and point the seeder at the copy.

    :param tmp_path: Per-test temp dir for the copy.
    :param monkeypatch: Used to repoint ``_POLLY_BUNDLE_SOURCE``.
    :returns: Path to the copied polly bundle directory.
    """
    import shutil

    dest = tmp_path / "polly_src"
    shutil.copytree(server_app._POLLY_BUNDLE_SOURCE, dest)
    monkeypatch.setattr(server_app, "_POLLY_BUNDLE_SOURCE", dest)
    return dest


def _independent_seed_stores(tmp_path: Path, label: str) -> _SeedStores:
    """A fresh, migrated, independent set of seed stores under ``tmp_path``."""
    from omnigent.db.utils import get_or_create_engine

    uri = f"sqlite:///{tmp_path / f'{label}.db'}"
    get_or_create_engine(uri)  # run migrations, same path as production
    artifact_store = LocalArtifactStore(str(tmp_path / f"{label}-artifacts"))
    return _SeedStores(
        agent_store=SqlAlchemyAgentStore(uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / f"{label}-cache",
        ),
    )


def test_builtin_agent_id_is_stable_across_independent_stores(tmp_path: Path) -> None:
    """A built-in's id is identical across two independent fresh stores — the
    contract the multi-tenant deployment needs. A revert to the random
    ``generate_agent_id()`` makes the two ids differ and fails this test."""
    from omnigent.db.utils import builtin_agent_id

    a = _independent_seed_stores(tmp_path, "a")
    b = _independent_seed_stores(tmp_path, "b")
    server_app._ensure_default_polly_agent(a.agent_store, a.artifact_store, a.agent_cache)
    server_app._ensure_default_polly_agent(b.agent_store, b.artifact_store, b.agent_cache)

    seeded_a = a.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    seeded_b = b.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert seeded_a is not None and seeded_b is not None
    assert seeded_a.id == seeded_b.id == builtin_agent_id(server_app._POLLY_AGENT_NAME)


def test_ensure_extra_builtin_agents_skips_bad_path_and_seeds_good(
    seed_stores: _SeedStores,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad entry in OMNIGENT_BUILTIN_AGENT_DIRS is logged + skipped, not fatal.

    Operator-supplied paths may be wrong (typo, stale mount). One bad entry
    must not crash server startup nor block a valid entry from registering.
    A regression that lets ``materialize_bundle``'s ``FileNotFoundError``
    propagate would raise here (server wouldn't start) and the good agent
    would never seed.
    """
    good = tmp_path / "extra-good.yaml"
    good.write_text(
        "name: extra-good\n"
        "executor:\n"
        "  harness: claude-sdk\n"
        "  model: claude-sonnet-4-20250514\n"
        "prompt: hi\n"
    )
    missing = tmp_path / "does-not-exist.yaml"
    # Bad path first so the good one only seeds if the loop survives the bad.
    monkeypatch.setenv(server_app._EXTRA_BUILTIN_AGENTS_ENV, f"{missing}{os.pathsep}{good}")

    # Must not raise despite the missing path.
    server_app._ensure_extra_builtin_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )

    # The valid spec registered as a built-in (its file stem is the name);
    # the missing one is absent — proving skip-and-continue, not abort.
    seeded = seed_stores.agent_store.get_by_name("extra-good")
    assert seeded is not None, "valid extra built-in must seed even after a bad entry"
    assert seeded.session_id is None, "extra built-ins must be session-scope NULL"
    assert seed_stores.agent_store.get_by_name("does-not-exist") is None


@pytest.mark.posix_only
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["normal", "cancelled"])
async def test_startup_keeps_loop_responsive_during_login_shell_lookup(
    runtime_init: None,
    seed_stores: _SeedStores,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    """A slow login lookup lets the loop run and cancellation still finishes ordered writes."""
    import pwd
    import shutil

    from omnigent.spec.types import AgentSpec
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore

    settings = ProactiveAgentSettingsStore(db_uri)
    settings.set_prompt_override("Use the workspace prompt.", actor=None)
    app = server_app.create_app(
        agent_store=seed_stores.agent_store,
        artifact_store=seed_stores.artifact_store,
        agent_cache=seed_stores.agent_cache,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        proactive_agent_settings_store=settings,
    )
    zsh = tmp_path / "zsh"
    zsh.touch(mode=0o755)
    harness_root = tmp_path / "harness"
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(harness_root))
    monkeypatch.delenv("SHELL", raising=False)
    loop = asyncio.get_running_loop()
    lookup_started = asyncio.Event()
    release_lookup = threading.Event()

    def slow_lookup(uid: int) -> pwd.struct_passwd:
        loop.call_soon_threadsafe(lookup_started.set)
        assert release_lookup.wait(timeout=budget(5)), "account lookup blocked the event loop"
        return pwd.struct_passwd(("user", "", uid, 0, "", str(tmp_path), str(zsh)))

    # Watch the real teardown on both normal exit and cancellation during startup.
    rmtree = shutil.rmtree
    cleanup_threads: list[int] = []

    def record_cleanup(path: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(path, Path) and path.parent == harness_root:
            cleanup_threads.append(threading.get_ident())
        rmtree(path, *args, **kwargs)

    async def start() -> None:
        async with app.router.lifespan_context(app):
            assert not cancel

    monkeypatch.setattr(pwd, "getpwuid", slow_lookup)
    monkeypatch.setattr(shutil, "rmtree", record_cleanup)
    async with asyncio.TaskGroup() as tasks:
        startup = tasks.create_task(start())
        try:
            await asyncio.wait_for(lookup_started.wait(), timeout=budget(10))
            if cancel:
                startup.cancel()
        finally:
            release_lookup.set()

    def seeded_spec(name: str) -> AgentSpec:
        agent = seed_stores.agent_store.get_by_name(name)
        assert agent is not None
        return seed_stores.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )

    assert startup.cancelled() is cancel
    terminals = seeded_spec(QWEN_NATIVE_AGENT_NAME).terminals
    assert terminals and next(iter(terminals)) == "zsh"
    assert seeded_spec(PROACTIVE_AGENT_NAME).instructions == "Use the workspace prompt."
    assert cleanup_threads and threading.get_ident() not in cleanup_threads
    assert not list(harness_root.glob("ap-*"))


def test_ensure_default_native_agents_seeds_qwen_card(seed_stores: _SeedStores) -> None:
    """
    The native seeding loop registers qwen-native-ui as a picker-renderable built-in.

    The new-session picker reads built-ins from ``GET /v1/agents``; without this
    seeder Qwen Code only appears after the ``omnigent qwen`` CLI first registers
    it, so it was absent from the Web UI dropdown.
    """
    server_app._ensure_default_native_agents(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    seeded = seed_stores.agent_store.get_by_name(QWEN_NATIVE_AGENT_NAME)
    assert seeded is not None, "qwen-native-ui was not registered"
    assert seeded.name == QWEN_NATIVE_AGENT_NAME
    # The bundle must be retrievable, not just referenced.
    assert seed_stores.artifact_store.get(seeded.bundle_location) is not None


def test_ensure_default_native_agents_seeds_every_native_agent(
    seed_stores: _SeedStores,
) -> None:
    """
    The loop seeds every ``NATIVE_CODING_AGENTS`` entry under its stable id.

    Guards the whole seeded set (not just one card): each native agent must be
    registered as a session-scope-NULL built-in, keyed by its name-derived
    :func:`builtin_agent_id`, with a retrievable bundle. A harness dropped from
    the loop — or seeded under the wrong name/id — is caught here.
    """
    from omnigent.db.utils import builtin_agent_id
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

    server_app._ensure_default_native_agents(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    for agent in NATIVE_CODING_AGENTS:
        seeded = seed_stores.agent_store.get_by_name(agent.agent_name)
        assert seeded is not None, f"{agent.agent_name} was not registered"
        assert seeded.id == builtin_agent_id(agent.agent_name)
        assert seeded.session_id is None, "built-ins must be session-scope NULL"
        assert seed_stores.artifact_store.get(seeded.bundle_location) is not None


@pytest.mark.parametrize("allowlist", [None, frozenset()], ids=["unset", "empty-allowlist"])
def test_ensure_default_acp_agents_seeds_configured_agent(
    seed_stores: _SeedStores,
    monkeypatch: pytest.MonkeyPatch,
    allowlist: frozenset[str] | None,
) -> None:
    """A configured ``acp:<slug>`` agent becomes a picker-renderable built-in.

    This is the ACP analogue of the native seeding: the New-Session picker reads
    built-ins from ``GET /v1/agents``, so a configured ACP agent must seed to
    appear — the same way ``opencode-native-ui`` etc. do. It is the operator's
    own agent, so an ``OMNIGENT_SEEDED_AGENTS`` allowlist never trims it; the
    packaged ACP rows do obey the allowlist.

    **What breaks if this fails**: a user with Devin (or any ``acp:`` agent) set
    up on their machine never sees it in the web picker.
    """
    from omnigent.db.utils import builtin_agent_id
    from omnigent.onboarding.acp_auth import AcpAgentEntry

    # A display label with a space ("Gemini CLI") must not become the agent name
    # (spec names are [a-zA-Z0-9_-]+); the slug is used instead.
    entry = AcpAgentEntry(
        slug="gemini-cli", name="Gemini CLI", command="gemini --experimental-acp"
    )
    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda *a, **k: [entry])
    # No builtin ACP CLI installed, so only the configured agent seeds.
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _b, **k: None)

    owned = server_app._ensure_default_acp_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache, allowlist
    )

    # Keyed by the slug, not the label.
    seeded = seed_stores.agent_store.get_by_name("gemini-cli")
    assert seeded is not None, "configured acp:<slug> agent was not seeded into the picker"
    assert seed_stores.agent_store.get_by_name("Gemini CLI") is None, (
        "the invalid space-bearing label must not be used as the agent name"
    )
    assert seeded.id == builtin_agent_id("gemini-cli")
    assert seeded.session_id is None, "built-ins must be session-scope NULL"
    assert seed_stores.artifact_store.get(seeded.bundle_location) is not None
    assert "gemini-cli" not in owned
    assert "grok" in owned
    assert (seed_stores.agent_store.get_by_name("grok") is not None) == (allowlist is None)

    # Startup as a whole keeps it visible too, though its row has a built-in id.
    if allowlist is None:
        monkeypatch.delenv(SEEDED_AGENTS_ENV, raising=False)
    else:
        monkeypatch.setenv(SEEDED_AGENTS_ENV, ",".join(sorted(allowlist)))
    suppressed = server_app._ensure_default_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )
    assert "gemini-cli" not in suppressed


def test_ensure_default_acp_agents_seeds_builtin_cli_rows_without_a_local_binary(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every builtin ACP CLI row seeds even when no vendor CLI is on this host.

    The vendor CLI runs on the *executing* host (the attached runner), not on the
    server, so the server's own PATH says nothing about launchability. The picker
    hides a row the selected host can't run via that host's ``configured_harnesses``
    readiness map — the same way natives are seeded unconditionally and filtered.

    **What breaks if this fails**: on a remote server (no vendor CLI in its
    container) Devin and Grok vanish from the New Chat picker even though the Mac
    runner attached to it has them installed — the row is never seeded, so no
    per-host filter can bring it back.
    """
    from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES

    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda *a, **k: [])
    # No vendor CLI resolves here — the remote-server / app-container shape.
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _b, **k: None)

    server_app._ensure_default_acp_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )
    # Keyed by the catalog id (a valid slug), not the display label.
    for key in ACP_CLI_HARNESSES:
        assert seed_stores.agent_store.get_by_name(key) is not None, (
            f"builtin ACP CLI {key!r} was not seeded"
        )


def test_ensure_default_acp_agents_configured_agent_beats_same_slug_builtin(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A configured agent whose slug is a builtin row id keeps its own command.

    ``AcpAgentEntry(name="Devin")`` slugifies to ``devin``, which is also a
    catalog row id, so both sources seed the same :func:`builtin_agent_id`. The
    row must be skipped rather than seeded second and overwriting the user's
    entry — while an unrelated row (``grok``) still seeds alongside.

    **What breaks if this fails**: picking "Devin" in the web picker silently
    runs the fixed row argv (account-default model) instead of the command the
    user configured, e.g. ``devin acp --model swe-1-7-medium``.
    """
    import io
    import tarfile

    from omnigent.db.utils import builtin_agent_id
    from omnigent.onboarding.acp_auth import AcpAgentEntry
    from omnigent.spec import load

    entry = AcpAgentEntry(slug="devin", name="Devin", command="devin acp --model swe-1-7-medium")
    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda *a, **k: [entry])
    # Both vendor CLIs are installed, so the devin row would otherwise seed too.
    monkeypatch.setattr(
        "omnigent._platform.resolve_cli_binary", lambda _b, **k: "/usr/local/bin/x"
    )

    server_app._ensure_default_acp_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )

    seeded = seed_stores.agent_store.get_by_name("devin")
    assert seeded is not None
    assert seeded.id == builtin_agent_id("devin"), "both sources key the same id"
    assert seed_stores.agent_store.get_by_name("grok") is not None, (
        "a non-colliding builtin row must still seed"
    )

    # Presence is not enough — assert the surviving row launches the *configured*
    # harness, since the bug was an overwrite that kept the name and lost the spec.
    bundle = seed_stores.artifact_store.get(seeded.bundle_location)
    assert bundle is not None
    dest = tmp_path / "seeded"
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as tf:
        tf.extractall(dest, filter="data")
    assert load(dest).executor.config["harness"] == "acp:devin"


def test_ensure_default_acp_agents_seeds_no_slug_rows_without_acp_config(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty ``acp:`` block seeds no ``acp:<slug>`` row — only catalog rows.

    Unlike a builtin row, a configured agent's launch command is resolved from the
    host's own ``acp:`` block at spawn time, so a slug this host never defined could
    not launch anywhere. Only the fixed catalog rows are host-independent.

    **What breaks if this fails**: the picker grows a row for a slug no config
    defines, and choosing it fails at spawn with an unresolvable ACP command.
    """
    from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES

    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda *a, **k: [])
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _b, **k: None)

    server_app._ensure_default_acp_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )
    assert seed_stores.agent_store.get_by_name("kilocode") is None, (
        "a slug absent from config must not be seeded"
    )
    seeded = {
        key for key in ACP_CLI_HARNESSES if seed_stores.agent_store.get_by_name(key) is not None
    }
    assert seeded == set(ACP_CLI_HARNESSES), "catalog rows are host-independent and always seed"


def test_ensure_default_acp_agents_survives_unreadable_config(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed ``acp:`` block is skipped, never fatal to server startup."""

    def _boom(*_a: object, **_k: object) -> list[object]:
        raise ValueError("bad acp: block")

    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", _boom)
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _b, **k: None)

    # Must not raise — startup calls this and a bad user config can't take the
    # whole server down.
    server_app._ensure_default_acp_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )

    # Nor does it hide the operator's agent an earlier boot seeded under a built-in id.

    server_app._ensure_builtin_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
        name="my-acp",
        bundle_bytes=server_app._build_acp_bundle(harness="acp:my-acp", name="my-acp"),
    )
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "claude-native-ui")
    suppressed = server_app._ensure_default_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )
    assert "my-acp" not in suppressed
    assert seed_stores.agent_store.get_by_name("my-acp") is not None
    # Packaged built-ins the allowlist leaves out are still hidden.
    assert server_app._DEBBY_AGENT_NAME in suppressed


def test_build_acp_bundle_carries_the_harness_id(tmp_path: Path) -> None:
    """The seeded bundle's spec runs on ``acp:<slug>`` — resolved at spawn.

    **What breaks if this fails**: the picker row exists but launches the wrong
    (or no) ACP agent because the harness id didn't reach the bundle.
    """
    import io
    import tarfile

    from omnigent.spec import load

    data = server_app._build_acp_bundle(harness="acp:devin", name="devin")
    dest = tmp_path / "bundle"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        tf.extractall(dest, filter="data")
    spec = load(dest)
    assert spec.name == "devin"
    assert spec.executor.config["harness"] == "acp:devin"


def test_ensure_default_native_agents_raises_when_provider_missing(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native agent with no provider row raises instead of silently unseeding."""
    from omnigent.errors import OmnigentError

    monkeypatch.setattr(server_app, "native_provider_for_key", lambda _key: None)
    with pytest.raises(OmnigentError, match="no provider row to seed from"):
        server_app._ensure_default_native_agents(
            seed_stores.agent_store,
            seed_stores.artifact_store,
            seed_stores.agent_cache,
        )


def test_build_native_bundle_raises_without_materialize_hook() -> None:
    """A provider missing its ``materialize_agent_spec`` hook raises loudly."""
    from omnigent.errors import OmnigentError
    from omnigent.harness_plugins import NativeHarnessProvider

    provider = NativeHarnessProvider(
        key="ghost",
        run_native="omnigent.ghost_native:run_ghost_native",
        auto_create_terminal="omnigent.runner.native:_launch_ghost",
        input_ready_probe="omnigent.ghost_native.bridge:native_input_ready",
        materialize_agent_spec=None,
    )
    with pytest.raises(OmnigentError, match="no materialize_agent_spec hook"):
        server_app._build_native_bundle(provider)


def test_ensure_default_native_agents_is_idempotent(seed_stores: _SeedStores) -> None:
    """A second seed call is a no-op — startup runs the seeder every boot."""
    server_app._ensure_default_native_agents(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    first = seed_stores.agent_store.get_by_name(QWEN_NATIVE_AGENT_NAME)
    assert first is not None
    server_app._ensure_default_native_agents(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    page = seed_stores.agent_store.list(limit=100)
    qwen_rows = [a for a in page.data if a.name == QWEN_NATIVE_AGENT_NAME]
    assert len(qwen_rows) == 1
    assert qwen_rows[0].id == first.id
    assert qwen_rows[0].version == first.version == 1


def test_ensure_default_polly_agent_seeds_card(seed_stores: _SeedStores) -> None:
    """
    Seeding registers polly as a built-in the picker can render.

    The new-session picker reads built-ins from ``GET /v1/agents`` and
    renders each as a card; this is what makes polly launchable next
    to Claude Code.
    """
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    seeded = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert seeded is not None, "polly was not registered"
    assert seeded.name == "polly"
    # The bundle must be retrievable, not just referenced.
    assert seed_stores.artifact_store.get(seeded.bundle_location) is not None


def test_ensure_default_antigravity_agent_seeds_card(seed_stores: _SeedStores) -> None:
    """
    Seeding registers antigravity-native-ui as a built-in the picker renders.

    This is what makes "Antigravity" launchable from the web-UI new-session
    picker next to Claude Code and Codex. The agent must be session-scope
    NULL (a built-in) and carry the ``antigravity-native`` harness so the
    runner boots the agy native terminal rather than an SDK harness.
    """
    server_app._ensure_default_native_agents(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    seeded = seed_stores.agent_store.get_by_name(ANTIGRAVITY_NATIVE_AGENT_NAME)
    assert seeded is not None, "antigravity-native-ui was not registered"
    assert seeded.name == ANTIGRAVITY_NATIVE_AGENT_NAME
    # Built-ins are session-scope NULL so ``GET /v1/agents`` (which filters on
    # ``session_id IS NULL``) returns them to the picker.
    assert seeded.session_id is None
    # The bundle must be retrievable, not just referenced.
    assert seed_stores.artifact_store.get(seeded.bundle_location) is not None
    # The materialized spec must carry the native harness — the contract the
    # server's _native_terminal_runtime + runner auto-create key off.
    loaded = seed_stores.agent_cache.load(seeded.id, seeded.bundle_location, expand_env=False)
    assert loaded.spec.executor.config.get("harness") == "antigravity-native"


def test_ensure_default_agents_includes_antigravity(seed_stores: _SeedStores) -> None:
    """
    The startup seeder registers the antigravity built-in alongside the others.

    ``_ensure_default_agents`` is the single call the server lifespan makes; a
    regression that drops the antigravity line would silently remove it from the
    picker even though its helper still works.
    """
    server_app._ensure_default_agents(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    assert seed_stores.agent_store.get_by_name(ANTIGRAVITY_NATIVE_AGENT_NAME) is not None


def test_ensure_default_polly_agent_is_idempotent(seed_stores: _SeedStores) -> None:
    """
    A second seed call is a no-op — it must not register a duplicate.

    Startup runs the seeder every boot; a non-idempotent seeder would
    accumulate a new polly agent on each restart and break the
    unique-name invariant the store enforces.
    """
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    first = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert first is not None
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    # Exactly one polly row, and it's the same agent id as the first
    # seed (no replacement, no duplicate).
    page = seed_stores.agent_store.list(limit=100)
    polly_rows = [a for a in page.data if a.name == "polly"]
    assert len(polly_rows) == 1
    assert polly_rows[0].id == first.id
    # Unchanged re-seed must not bump version (a bump = nondeterministic bundle).
    assert polly_rows[0].version == first.version == 1


def test_ensure_default_polly_agent_refreshes_on_spec_change(
    seed_stores: _SeedStores, polly_src_copy: Path
) -> None:
    """
    A changed on-disk bundle refreshes the existing row in place.

    This is the regression guard for the seed-once bug: when a new wheel
    shipped a changed polly spec, the old seeder saw the row already
    existed and returned early, so the deployed app kept serving the
    stale bundle forever. The fix re-bundles and updates in place.
    """
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    first = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert first is not None
    assert first.version == 1

    # Simulate a new wheel shipping changed bundle content.
    (polly_src_copy / "NEW_FILE.md").write_text("shipped in the new wheel")

    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    refreshed = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert refreshed is not None
    # Same agent_id keeps task history (a delete would cascade the tasks FK).
    assert refreshed.id == first.id
    # Bundle + version refreshed in place; under seed-once both stayed stale (the bug).
    assert refreshed.version == 2
    assert refreshed.bundle_location != first.bundle_location
    # One row (refresh, not duplicate); new bundle is retrievable.
    page = seed_stores.agent_store.list(limit=100)
    assert len([a for a in page.data if a.name == "polly"]) == 1
    assert seed_stores.artifact_store.get(refreshed.bundle_location) is not None


def test_ensure_default_polly_agent_no_churn_on_mtime_change(
    seed_stores: _SeedStores, polly_src_copy: Path
) -> None:
    """
    A redeploy with unchanged content does NOT refresh the row.

    A wheel reinstall stamps fresh mtimes on identical files. Because
    :func:`server_app._tar_gz_dir` normalizes tar member metadata, the
    bundle bytes (and thus the content hash) are unchanged, so the
    seeder is a no-op. Without that normalization the hash would shift
    on every deploy and the version would climb forever.
    """
    import os

    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    first = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert first is not None
    assert first.version == 1

    # Simulate a wheel reinstall: same content, brand-new mtimes.
    bumped = 1_700_000_000  # fixed mtime, != the copy's
    os.utime(polly_src_copy, (bumped, bumped))
    for path in polly_src_copy.rglob("*"):
        os.utime(path, (bumped, bumped))

    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    after = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert after is not None
    # Unchanged content → no-op; a v2 here means tar mtimes leaked into the hash.
    assert after.version == 1
    assert after.bundle_location == first.bundle_location


def test_ensure_default_polly_agent_repairs_stale_cache(
    seed_stores: _SeedStores, polly_src_copy: Path
) -> None:
    """
    A matching-hash re-seed repairs a stale local agent cache.

    ``AgentCache.load`` is keyed by ``agent_id`` and trusts its cached
    entry without checking ``bundle_location``. If a replica boots with
    a cache that lags the (already-current) DB row — or a prior boot's
    cache swap failed after the row update — the seeder must not just
    early-return and keep serving the stale spec; it evicts so the next
    load re-fetches the row's bundle. Without the evict this test fails:
    ``load`` would return the poisoned spec.
    """
    import shutil

    import yaml

    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    agent = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert agent is not None
    real_desc = seed_stores.agent_cache.load(agent.id, agent.bundle_location).spec.description

    # Poison the local cache with a different spec (a lagging replica's stale cache).
    stale_src = polly_src_copy.parent / "stale"
    shutil.copytree(polly_src_copy, stale_src)
    config = stale_src / "config.yaml"
    raw = yaml.safe_load(config.read_text())
    raw["description"] = "STALE CACHED SPEC"
    config.write_text(yaml.safe_dump(raw, sort_keys=False))
    seed_stores.agent_cache.replace(
        agent.id, agent.bundle_location, server_app._tar_gz_dir(stale_src)
    )
    poisoned = seed_stores.agent_cache.load(agent.id, agent.bundle_location).spec.description
    assert poisoned == "STALE CACHED SPEC"

    # Re-seed: source unchanged → hash matches the row (the early-return path).
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    # Cache was evicted, so load now returns the row's real bundle, not the poison.
    repaired = seed_stores.agent_cache.load(agent.id, agent.bundle_location).spec.description
    assert repaired == real_desc
    assert repaired != "STALE CACHED SPEC"


def test_ensure_default_polly_agent_repairs_lost_bundle_blob(
    seed_stores: _SeedStores,
) -> None:
    """
    A matching-hash re-seed restores a bundle blob lost from the store.

    The matching-hash fast path trusts the artifact store without
    checking the blob is present. If the row survives but the bundle is
    gone (artifacts pruned, or the DB restored without the matching
    store), every restart re-computes the same hash, matches the stored
    ``bundle_location``, and returns without re-``put``-ing — so boot can
    never self-heal and each session launch raises ``failed to load
    agent spec``. The seeder must re-``put`` on the matching path when
    the store is missing the blob. Without the fix this test fails: the
    blob stays absent and the reload raises ``KeyError``.
    """
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    agent = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert agent is not None
    assert seed_stores.artifact_store.exists(agent.bundle_location)

    # Lose the blob while the row survives, and drop the local cache so
    # nothing masks the missing bundle at load time.
    seed_stores.artifact_store.delete(agent.bundle_location)
    seed_stores.agent_cache.evict(agent.id)
    assert not seed_stores.artifact_store.exists(agent.bundle_location)

    # Re-seed: source unchanged → hash matches the row (the fast path).
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    # The fast path re-put the lost bundle: the store has it again and a
    # fresh load succeeds instead of raising.
    assert seed_stores.artifact_store.exists(agent.bundle_location)
    reloaded = seed_stores.agent_cache.load(agent.id, agent.bundle_location)
    assert reloaded.spec is not None
    # Row untouched on the matching path: same location, no version bump.
    still = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert still is not None
    assert still.bundle_location == agent.bundle_location
    assert still.version == agent.version


def test_ensure_default_polly_agent_repairs_legacy_prefixed_bundle_location(
    seed_stores: _SeedStores,
) -> None:
    """
    The lost-blob repair targets the row's own ``bundle_location``, so it
    also heals a legacy ``ag_``-prefixed one.

    Rows seeded before the binary-uuid migration keep an ``ag_``-prefixed
    left segment in ``bundle_location`` while ``id`` is bare hex (the
    migration excluded ``bundle_location`` as a physical artifact key), and
    they reach the matching-hash path through the sha-segment compare.

    What breaks if this fails: keying the repair off ``f"{id}/{hash}"``
    probes and writes a key nothing reads, so an upgraded deployment whose
    built-in blob was pruned keeps raising ``failed to load agent spec`` on
    every session launch while boot leaves an orphan bundle behind.
    """
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )
    agent = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert agent is not None
    bundle_hash = agent.bundle_location.rsplit("/", 1)[-1]
    bundle_bytes = seed_stores.artifact_store.get(agent.bundle_location)

    # Rewrite the row into the pre-migration shape: bare-hex id, blob and
    # location under the ``ag_``-prefixed physical key.
    legacy_loc = f"ag_{agent.id}/{bundle_hash}"
    seed_stores.artifact_store.put(legacy_loc, bundle_bytes)
    seed_stores.artifact_store.delete(agent.bundle_location)
    legacy = seed_stores.agent_store.update(agent.id, legacy_loc)
    assert legacy is not None

    # Lose the blob while the row survives, and drop the local cache so
    # nothing masks the missing bundle at load time.
    seed_stores.artifact_store.delete(legacy_loc)
    seed_stores.agent_cache.evict(agent.id)
    assert not seed_stores.artifact_store.exists(legacy_loc)

    # Re-seed: source unchanged -> hash matches the row (the fast path).
    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    # Repaired at the key the loader reads, and nothing written to the
    # bare-hex key the row does not point at.
    assert seed_stores.artifact_store.exists(legacy_loc)
    assert not seed_stores.artifact_store.exists(f"{agent.id}/{bundle_hash}")
    reloaded = seed_stores.agent_cache.load(agent.id, legacy_loc)
    assert reloaded.spec is not None
    # Row untouched on the matching path: same location, no version bump.
    still = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert still is not None
    assert still.bundle_location == legacy_loc
    assert still.version == legacy.version


def test_tar_gz_dir_is_order_independent(tmp_path: Path) -> None:
    """
    Same content, different file-creation order → identical bundle bytes.

    Content-addressing only works if the bundle hash depends solely on
    content, not on the order entries happen to land on disk across
    machines. Guards the determinism the seeder's no-op detection
    relies on; would fail if the packer stopped sorting members.
    """
    import os

    def build(order: list[str]) -> bytes:
        root = tmp_path / f"bundle-{'-'.join(order)}"
        (root / "sub").mkdir(parents=True)
        for name in order:
            (root / name).write_text(f"content-of-{name}")
        (root / "sub" / "nested.txt").write_text("nested")
        # Vary mtimes too, so this also pins content-only hashing.
        for path in root.rglob("*"):
            os.utime(path, (1, 1))
        return server_app._tar_gz_dir(root)

    assert build(["z.yaml", "a.yaml", "m.yaml"]) == build(["a.yaml", "m.yaml", "z.yaml"])


def test_tar_gz_dir_ignores_mode_bits(tmp_path: Path) -> None:
    """
    A chmod-only difference must not change the bundle bytes.

    Package vs install environments can hand the same file different
    mode bits; :func:`server_app._normalize_tarinfo` pins a canonical
    mode so that doesn't bump the content hash. Safe because extraction
    uses ``set_attrs=False``, so on-disk permissions don't depend on
    the tar mode. Would fail if mode were left in the hash input.
    """
    import os

    def build(mode: int) -> bytes:
        root = tmp_path / f"bundle-{mode:o}"
        root.mkdir()
        config = root / "config.yaml"
        config.write_text("name: x")
        os.chmod(config, mode)
        return server_app._tar_gz_dir(root)

    assert build(0o600) == build(0o644)


def test_ensure_default_polly_agent_skips_when_bundle_absent(
    seed_stores: _SeedStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    No bundle on disk → no card. Seeding is skipped, not errored.

    On a deployment that didn't package the ``examples/polly`` bundle,
    seeding must skip silently so startup doesn't fail and no broken
    card (an agent that can't launch here) appears.
    """
    monkeypatch.setattr(server_app, "_POLLY_BUNDLE_SOURCE", tmp_path / "no-such-polly")

    server_app._ensure_default_polly_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    assert seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME) is None


def test_ensure_default_debby_agent_seeds_card(seed_stores: _SeedStores) -> None:
    """
    Seeding registers debby as a built-in the picker can render.

    The new-session picker reads built-ins from ``GET /v1/agents`` and
    renders each as a card; this is what makes debby launchable next
    to Claude Code, Codex, and polly. The deeper refresh/idempotency
    behavior lives in the shared ``_ensure_builtin_agent`` and is
    covered by the polly tests above — this verifies debby's wiring
    (name constant, packaged bundle source) specifically.
    """
    server_app._ensure_default_debby_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    seeded = seed_stores.agent_store.get_by_name(server_app._DEBBY_AGENT_NAME)
    assert seeded is not None, "debby was not registered"
    assert seeded.name == "debby"
    # The bundle must be retrievable, not just referenced.
    assert seed_stores.artifact_store.get(seeded.bundle_location) is not None


def test_ensure_default_debby_agent_skips_when_bundle_absent(
    seed_stores: _SeedStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    No bundle on disk → no card. Seeding is skipped, not errored.

    On a deployment that didn't package the ``examples/debby`` bundle,
    seeding must skip silently so startup doesn't fail and no broken
    card (an agent that can't launch here) appears.
    """
    monkeypatch.setattr(server_app, "_DEBBY_BUNDLE_SOURCE", tmp_path / "no-such-debby")

    server_app._ensure_default_debby_agent(
        seed_stores.agent_store,
        seed_stores.artifact_store,
        seed_stores.agent_cache,
    )

    assert seed_stores.agent_store.get_by_name(server_app._DEBBY_AGENT_NAME) is None


@pytest.mark.parametrize(
    "seeder",
    [server_app._ensure_default_polly_agent, server_app._ensure_default_debby_agent],
    ids=["polly", "debby"],
)
def test_bundle_agent_seeders_skip_when_not_allowlisted(
    seed_stores: _SeedStores, seeder: Callable[..., frozenset[str]]
) -> None:
    """Polly and Debby are gated like the native rows and still return their name."""
    (name,) = seeder(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache, frozenset()
    )

    assert seed_stores.agent_store.get_by_name(name) is None


def test_ensure_default_agents_hides_trimmed_rows_without_deleting_them(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trimmed boot still seeds native rows; unset hides nothing; trimming again keeps rows."""
    stores = (seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache)
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "claude-native-ui")
    suppressed = server_app._ensure_default_agents(*stores)
    # Imports and smart routing bind native rows by id, so trimming only hides them.
    assert seed_stores.agent_store.get_by_name("codex-native-ui") is not None
    assert "codex-native-ui" in suppressed

    monkeypatch.delenv(SEEDED_AGENTS_ENV, raising=False)
    assert server_app._ensure_default_agents(*stores) == frozenset()
    polly = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert polly is not None

    monkeypatch.setenv(SEEDED_AGENTS_ENV, "claude-native-ui")
    suppressed = server_app._ensure_default_agents(*stores)

    assert {server_app._POLLY_AGENT_NAME, "codex-native-ui"} <= suppressed
    assert "claude-native-ui" not in suppressed
    kept = seed_stores.agent_store.get_by_name(server_app._POLLY_AGENT_NAME)
    assert kept is not None and kept.id == polly.id


@pytest.mark.parametrize("name", ["house-agent", "polly"], ids=["own-name", "packaged-name"])
def test_ensure_default_agents_never_suppresses_operator_extras(
    seed_stores: _SeedStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Operator extras survive an empty allowlist, even under a packaged name."""
    spec = tmp_path / f"{name}.yaml"
    spec.write_text(f"name: {name}\nexecutor:\n  harness: claude-sdk\nprompt: hi\n")
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "")
    monkeypatch.setenv(server_app._EXTRA_BUILTIN_AGENTS_ENV, str(spec))

    suppressed = server_app._ensure_default_agents(
        seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
    )

    assert seed_stores.agent_store.get_by_name(name) is not None
    assert name not in suppressed
    assert server_app._DEBBY_AGENT_NAME in suppressed


def test_ensure_default_agents_keeps_an_extra_whose_path_is_gone(
    seed_stores: _SeedStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extra seeded on an earlier boot isn't retired when its mount goes missing."""
    spec = tmp_path / "house-agent.yaml"
    spec.write_text("name: house-agent\nexecutor:\n  harness: claude-sdk\nprompt: hi\n")
    monkeypatch.setenv(server_app._EXTRA_BUILTIN_AGENTS_ENV, str(spec))
    stores = (seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache)
    assert server_app._ensure_extra_builtin_agents(*stores) == {"house-agent"}
    spec.unlink()
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "")

    suppressed = server_app._ensure_default_agents(*stores)

    assert not spec.exists()
    assert "house-agent" not in suppressed


@pytest.mark.parametrize(
    ("allowlist", "devin_hidden"),
    [("claude-native-ui", True), ("claude-native-ui,devin", False)],
    ids=["left-out", "allowlisted"],
)
def test_ensure_default_agents_hides_a_built_in_row_an_earlier_version_seeded(
    seed_stores: _SeedStores,
    monkeypatch: pytest.MonkeyPatch,
    allowlist: str,
    devin_hidden: bool,
) -> None:
    """A retired built-in obeys the allowlist like a packaged one; other server agents don't."""
    from omnigent.db.utils import builtin_agent_id, generate_agent_id

    # Later rows sort after earlier ones, so the retired row lands past the first page.
    ticks = iter(range(1_000, 100_000))
    monkeypatch.setattr(
        "omnigent.stores.agent_store.sqlalchemy_store.now_epoch", lambda: next(ticks)
    )
    seed_stores.agent_store.create(generate_agent_id(), "house-agent", "house/bundle")
    for index in range(100):
        seed_stores.agent_store.create(generate_agent_id(), f"filler-{index}", "filler/bundle")
    stores = (seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache)
    # A server-owned row outside the current seed roster.
    server_app._ensure_builtin_agent(
        *stores,
        name="devin",
        bundle_bytes=server_app._build_acp_bundle(harness="devin", name="devin"),
    )
    # An operator's acp: agent no longer configured, and a row whose bundle is gone.
    server_app._ensure_builtin_agent(
        *stores,
        name="old-acp",
        bundle_bytes=server_app._build_acp_bundle(harness="acp:old-acp", name="old-acp"),
    )
    seed_stores.agent_store.create(builtin_agent_id("unreadable"), "unreadable", "gone/bundle")
    monkeypatch.setenv(SEEDED_AGENTS_ENV, allowlist)

    suppressed = server_app._ensure_default_agents(*stores)

    assert ("devin" in suppressed) is devin_hidden
    assert not {"house-agent", "old-acp", "unreadable"} & suppressed
    # Hidden, not deleted: sessions bound to the old row still find it.
    assert seed_stores.agent_store.get_by_name("devin") is not None


def test_ensure_default_agents_warns_on_unknown_allowlist_names(
    seed_stores: _SeedStores,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A typo hides every packaged agent, so the warning names it and the real roster."""
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "claude-native")
    with caplog.at_level("WARNING", logger=server_app.__name__):
        server_app._ensure_default_agents(
            seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache
        )

    warning = next(r.getMessage() for r in caplog.records if SEEDED_AGENTS_ENV in r.getMessage())
    assert "built-in: claude-native (" in warning
    assert "claude-native-ui" in warning


def test_ensure_default_agents_allowlist_recognizes_every_packaged_name(
    seed_stores: _SeedStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty allowlist hides every packaged row; naming them all hides none."""
    monkeypatch.setattr("omnigent.onboarding.acp_auth.acp_agents", lambda *a, **k: [])
    stores = (seed_stores.agent_store, seed_stores.artifact_store, seed_stores.agent_cache)
    monkeypatch.setenv(SEEDED_AGENTS_ENV, "")
    packaged = server_app._ensure_default_agents(*stores)

    def seeded() -> set[str]:
        # The proactive agent is seeded outside the allowlist and never listed.
        rows = seed_stores.agent_store.list(limit=200).data
        return {a.name for a in rows} - {PROACTIVE_AGENT_NAME}

    assert seeded() <= packaged

    monkeypatch.setenv(SEEDED_AGENTS_ENV, ",".join(sorted(packaged)))
    assert server_app._ensure_default_agents(*stores) == frozenset()
    assert seeded() == packaged


def _build_api_only_app(db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """Build an app with the web UI bundle ABSENT (the API-only branch).

    The dev checkout has a built ``static/web-ui`` (so ``create_app`` would
    mount the SPA), so point ``_WEB_UI_DIST`` at an empty path to force the
    API-only fallback branch under test.
    """
    from omnigent.server.app import create_app
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    monkeypatch.setattr(server_app, "_WEB_UI_DIST", tmp_path / "no-web-ui")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        host_store=HostStore(db_uri),
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )


@pytest.mark.asyncio
async def test_api_only_root_serves_html_200_to_any_client(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a no-web-UI server, ``GET /`` always returns the HTML explainer with a
    200 — no content negotiation. A browser navigation and a plain JSON client
    get the same page (``/`` is not used for anything else)."""
    app = _build_api_only_app(db_uri, tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for headers in ({"accept": "text/html"}, {"accept": "application/json"}):
            resp = await c.get("/", headers=headers)
            assert resp.status_code == 200, headers
            assert resp.headers["content-type"].startswith("text/html"), headers
            assert "web UI" in resp.text
            assert "OMNIGENT_SKIP_WEB_UI" in resp.text


@pytest.mark.asyncio
async def test_api_only_unknown_path_gets_json_404(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown path still returns the exact default ``404 {"detail": "Not
    Found"}`` for every client — the landing is served only at ``/``, never as a
    catch-all, so API consumers that parse that body are unaffected."""
    app = _build_api_only_app(db_uri, tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for headers in ({"accept": "text/html"}, {"accept": "application/json"}):
            resp = await c.get("/c/4e92b5a0c0ee6db3f874f9c4a3f855a5", headers=headers)
            assert resp.status_code == 404, headers
            assert resp.json() == {"detail": "Not Found"}, headers


@pytest.mark.asyncio
async def test_api_only_root_does_not_shadow_real_routes(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``/`` landing is an exact-path route, so real routes like ``/health``
    still serve their normal JSON even when the client prefers HTML."""
    app = _build_api_only_app(db_uri, tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/health", headers={"accept": "text/html"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_health_derives_runner_online_from_fresh_row_stamp(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """A runner whose tunnel lives on ANOTHER replica reads online here.

    Under host_id replica sharding, the replica holding a runner's tunnel
    stamps ``conversations.runner_last_seen`` (on connect + each ping-loop
    tick of that tunnel) and clears it on graceful disconnect. A replica
    serving ``/health`` with an EMPTY tunnel registry — this app — must
    derive ``runner_online`` from that stamp's freshness: fresh reads
    online, past the TTL reads offline (the self-correcting path for an
    ungraceful host/replica death), cleared reads offline immediately.
    """
    import time

    from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S

    wired = _build_liveness_app(db_uri, tmp_path)
    app = wired.app
    conversation_store = wired.conversation_store

    fresh = conversation_store.create_conversation(runner_id="rnr_remote_fresh")
    stale = conversation_store.create_conversation(runner_id="rnr_remote_stale")
    cleared = conversation_store.create_conversation(runner_id="rnr_remote_cleared")
    now = int(time.time())
    conversation_store.touch_runner_liveness(["rnr_remote_fresh"], now=now - 5)
    conversation_store.touch_runner_liveness(
        ["rnr_remote_stale"], now=now - RUNNER_LIVENESS_TTL_S - 5
    )
    conversation_store.touch_runner_liveness(["rnr_remote_cleared"], now=now - 5)
    conversation_store.clear_runner_liveness("rnr_remote_cleared")

    ids = ",".join([fresh.id, stale.id, cleared.id])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get(f"/health?session_ids={ids}")

    assert resp.status_code == 200
    sessions = resp.json()["sessions"]
    assert sessions[fresh.id]["runner_online"] is True
    assert sessions[stale.id]["runner_online"] is False
    assert sessions[cleared.id]["runner_online"] is False


# ── debug router loading (out-of-tree diagnostic endpoints) ──────────


def test_load_debug_routers_none_and_empty() -> None:
    """No configured modules → no routers, no error."""
    assert server_app._load_debug_routers(None) == []
    assert server_app._load_debug_routers([]) == []


def test_load_debug_routers_missing_module_is_skipped() -> None:
    """A module that can't be imported is logged and skipped, never raised.

    This is the production safety net: a stray ``debug_router_modules`` key
    naming an out-of-tree module absent from the install must not crash boot.
    """
    assert server_app._load_debug_routers(["nope.not.a.real.module"]) == []


def test_load_debug_routers_module_without_list_is_skipped() -> None:
    """A module lacking a DEBUG_ROUTERS list is skipped (uses a stdlib module)."""
    assert server_app._load_debug_routers(["json"]) == []


def test_load_debug_routers_collects_entries() -> None:
    """The benchmark debug router module exposes a mountable DEBUG_ROUTERS entry."""
    entries = server_app._load_debug_routers(["dev.benchmarks.omnigent.debug_router"])
    assert len(entries) == 1
    _router, prefix, tags = entries[0]
    assert prefix == "/debug"
    assert tags == ["debug"]


def test_session_id_from_request_parses_session_path() -> None:
    """The exception handlers read the session id off the request path.

    A ``/v1/sessions/<id>/…`` path yields the id (threaded into the 500 log so
    the debug-logs row is correlated); anything else yields ``None``.
    """
    from types import SimpleNamespace

    def _req(path: str) -> object:
        return SimpleNamespace(url=SimpleNamespace(path=path))

    parse = server_app._session_id_from_request
    assert parse(_req("/v1/sessions/conv_abc/events")) == "conv_abc"  # type: ignore[arg-type]
    assert parse(_req("/v1/sessions/conv_abc")) == "conv_abc"  # type: ignore[arg-type]
    assert parse(_req("/health")) is None  # type: ignore[arg-type]
    assert parse(_req("/v1/sessions")) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_offline_runner_is_logged_as_state_while_real_faults_stay_errors(
    app: FastAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Runner/host/sandbox state 503s log a stateful WARN; other 5xx keep ERROR.

    Both arms are asserted together because the point is the contrast:
    downgrading every 5xx would hide genuine faults just as effectively
    as an offline session's polling buried them.

    :param app: The real application, for its registered handlers.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    from omnigent.errors import ErrorCode, OmnigentError

    handler = app.exception_handlers[OmnigentError]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
            "raw_path": b"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
            "query_string": b"",
            "headers": [],
        }
    )

    state_codes = (
        ErrorCode.RUNNER_UNAVAILABLE,
        ErrorCode.HOST_OFFLINE,
        ErrorCode.SANDBOX_STARTING,
    )
    with caplog.at_level(logging.WARNING, logger="omnigent.server.app"):
        states = [
            await handler(request, OmnigentError("runner 'runner_token_x' is offline", code=code))
            for code in state_codes
        ]
        fault = await handler(request, OmnigentError("boom", code=ErrorCode.INTERNAL_ERROR))

    # The wire contract is untouched: only the log level moves.
    assert [r.status_code for r in states] == [503] * len(state_codes)
    assert fault.status_code == 500

    records = [r for r in caplog.records if r.name == "omnigent.server.app"]
    assert len(records) == len(state_codes) + 1, f"expected one record per error, got {records}"
    *unavailable, internal = records
    for record in unavailable:
        assert record.levelno == logging.WARNING
        # Raised deliberately from a known site, so a stack adds no information.
        assert record.exc_info is None
        assert "Internal error" not in record.getMessage()
    assert internal.levelno == logging.ERROR
    assert internal.exc_info is not None


def _terminal_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
            "raw_path": b"/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
            "query_string": b"",
            "headers": [],
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_after_s", "header", "parent_answer"),
    [
        pytest.param(1.2, "2", False, id="short-hint-rounded-up"),
        pytest.param(0.2, "1", False, id="sub-second-hint"),
        pytest.param(None, "60", False, id="no-hint"),
        pytest.param(900.0, "60", False, id="long-hint-capped"),
        pytest.param(None, "2", True, id="parent-answer-in-flight"),
    ],
)
async def test_rate_limited_error_says_when_to_retry(
    app: FastAPI, retry_after_s: float | None, header: str, parent_answer: bool
) -> None:
    """
    Rate limits and in-flight parent answers say when to retry; missing resources don't.

    :param app: The real application, for its registered handlers.
    :param retry_after_s: The limit's hint on the error.
    :param header: The ``Retry-After`` the response should carry.
    :returns: None.
    """
    import json

    from omnigent.errors import ErrorCode, OmnigentError, RateLimitedError

    handler = app.exception_handlers[OmnigentError]
    error = (
        OmnigentError("The parent is answering.", code=ErrorCode.PARENT_ANSWER_IN_FLIGHT)
        if parent_answer
        else RateLimitedError("Rate limited by the server.", retry_after_s=retry_after_s)
    )
    limited = await handler(
        _terminal_request(),
        error,
    )
    missing = await handler(
        _terminal_request(), OmnigentError("No such terminal.", code=ErrorCode.NOT_FOUND)
    )

    assert limited.status_code == (409 if parent_answer else 429)
    assert limited.headers["retry-after"] == header
    assert json.loads(limited.body)["error"] == {
        "code": error.code,
        "message": error.message,
    }
    assert missing.status_code == 404
    assert "retry-after" not in missing.headers


@pytest.mark.asyncio
async def test_the_cli_waits_out_a_short_hint_on_a_rate_limited_error(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The CLI's retry transport waits out this 429's short hint and re-sends.

    A fixed 60 s hint would reach the transport's 60 s budget, so it would give up at
    once instead.

    :param app: The real application, for its registered handlers.
    :param monkeypatch: Pytest attribute patcher, for the transport's clock and sleep.
    :returns: None.
    """
    from omnigent import sdk_rate_limit
    from omnigent.errors import OmnigentError, RateLimitedError

    limited = await app.exception_handlers[OmnigentError](
        _terminal_request(),
        RateLimitedError("Rate limited by the server.", retry_after_s=1.0),
    )
    replies = [
        httpx.Response(limited.status_code, headers=limited.headers.items(), content=limited.body),
        httpx.Response(200, json={"id": "terminal_codex_main"}),
    ]
    now = [1000.0]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(sdk_rate_limit, "_sleep", sleep)
    monkeypatch.setattr(sdk_rate_limit, "_clock", lambda: now[0])
    transport = sdk_rate_limit.RateLimitRetryTransport(
        httpx.MockTransport(lambda request: replies.pop(0))
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        response = await client.post(
            "/v1/sessions/79b22ebd2309e48fdeb450c65611d51b/resources/terminals",
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
        )

    assert response.status_code == 200
    assert len(waits) == 1 and 1.0 <= waits[0] < 2.0


@pytest.mark.asyncio
async def test_peer_cancelled_rpc_is_booked_upstream_while_real_faults_stay_unhandled(
    app: FastAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A peer-cancelled backing RPC books a coded WARN 499; real faults keep 500.

    Both arms are asserted together because the point is the contrast: the
    upstream cancelling an in-flight call (a teardown/restart burst) is an
    expected, retryable condition that must not read as an ERROR-level
    ``Unhandled exception``, while a genuinely uncoded fault must keep
    exactly that booking. The cancelled RPC is a structural stand-in (an
    exception class literally named ``RpcError`` with a ``code()`` status
    accessor) because the deployed build vendors grpc — the handler must
    match shape, not class identity.

    :param app: The real application, for its registered handlers.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    import json

    class _Status:
        name = "CANCELLED"

    class RpcError(Exception):
        def code(self) -> object:
            return _Status()

    handler = app.exception_handlers[Exception]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/v1/mas/workspace-tree/children",
            "raw_path": b"/v1/mas/workspace-tree/children",
            "query_string": b"",
            "headers": [],
        }
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.server.app"):
        cancelled = await handler(request, RpcError("RPC terminated with CANCELLED"))
        fault = await handler(request, RuntimeError("boom"))

    # The cancellation answers the coded, retryable 499; the fault keeps 500.
    assert cancelled.status_code == 499
    assert json.loads(cancelled.body)["error"]["code"] == "upstream_cancelled"
    assert fault.status_code == 500
    assert json.loads(fault.body)["error"]["code"] == "internal_error"
    # The server closes the socket after either answer, so both say so.
    assert cancelled.headers["connection"] == "close"
    assert fault.headers["connection"] == "close"

    records = [r for r in caplog.records if r.name == "omnigent.server.app"]
    assert len(records) == 2, f"expected one record per exception, got {records}"
    upstream, unhandled = records
    assert upstream.levelno == logging.WARNING
    assert not upstream.getMessage().startswith("Unhandled exception:")
    assert unhandled.levelno == logging.ERROR
    assert unhandled.getMessage().startswith("Unhandled exception:")


async def test_missing_conversation_is_a_404_not_an_unhandled_error(
    app: FastAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A store's not-found error must answer 404, not book an internal error.

    ``ConversationNotFoundError`` documents that "the route layer must return a
    typed 404", but with no handler registered it fell through to the catch-all
    and was logged as ``Unhandled exception`` with an ``internal_error`` 500 —
    so a caller referencing a deleted parent conversation read as a server
    fault and counted against the mid-session error rate.

    :param app: The real application, for its registered handlers.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    import json

    from omnigent.stores.conversation_store import ConversationNotFoundError

    handler = app.exception_handlers[ConversationNotFoundError]
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/sessions",
            "raw_path": b"/v1/sessions",
            "query_string": b"",
            "headers": [],
        }
    )

    with caplog.at_level(logging.INFO, logger="omnigent.server.app"):
        response = await handler(
            request, ConversationNotFoundError("parent conversation 776940532653827 not found")
        )

    assert response.status_code == 404
    assert json.loads(response.body)["error"]["code"] == "not_found"
    records = [r for r in caplog.records if r.name == "omnigent.server.app"]
    assert len(records) == 1, f"expected exactly one record, got {records}"
    # Traced, but not as a fault.
    assert records[0].levelno == logging.INFO
    assert not records[0].getMessage().startswith("Unhandled exception:")


# ---------------------------------------------------------------------------
# _on_runner_connect logging behaviour
# ---------------------------------------------------------------------------


def _build_minimal_app(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FastAPI, dict[str, object]]:
    """Create a minimal ``create_app`` instance and capture ``_on_runner_connect``.

    Patches ``create_runner_tunnel_router`` to snag the callback before it is
    buried in the tunnel route's closure, then calls ``create_app`` with real
    SQLite stores. Returns the app and a dict with key ``"callback"`` set to
    the captured async function.
    """
    import omnigent.server.app as app_module
    from omnigent.server.app import create_app
    from omnigent.server.routes.runner_tunnel import (
        create_runner_tunnel_router as real_create_router,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    captured: dict[str, object] = {}

    def _capture_router(*args: object, **kwargs: object) -> object:
        captured["callback"] = kwargs.get("on_runner_connect")
        return real_create_router(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(app_module, "create_runner_tunnel_router", _capture_router)

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )
    return app, captured


def _bind_sessions(db_uri: str, runner_id: str, count: int = 1) -> list[str]:
    """Create *count* sessions bound to *runner_id* and return their ids."""
    from omnigent.db.utils import generate_agent_id
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore as _AgentStore
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore as _ConvStore,
    )

    agent = _AgentStore(db_uri).create(generate_agent_id(), "test", "loc")
    conv_store = _ConvStore(db_uri)
    ids = []
    for _ in range(count):
        conv = conv_store.create_conversation(agent_id=agent.id)
        conv_store.set_runner_id(conv.id, runner_id)
        ids.append(conv.id)
    return ids


def _attach_live_connection(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, runner_id: str
) -> object:
    """Make the tunnel registry report a live connection and stub relay helpers."""
    import time
    import types

    import omnigent.server.routes.sessions as sessions_routes

    async def _noop_async(*_a: object, **_k: object) -> None:
        return None

    # Mirrors the RunnerSession fields _on_runner_connect reads.
    connection = types.SimpleNamespace(generation=1, connected_at=time.time())
    monkeypatch.setattr(app.state.tunnel_registry, "get", lambda _rid: connection)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay", lambda *a, **k: None)
    monkeypatch.setattr(sessions_routes, "prefetch_session_routing_catalogs", lambda *a, **k: None)
    monkeypatch.setattr(sessions_routes, "_publish_runner_recovered_status", _noop_async)
    monkeypatch.setattr(
        app.state.runner_session_initializer, "require_generation", lambda *a, **k: None
    )
    return connection


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["runner_unavailable", "wrong_replica"])
async def test_on_runner_connect_offline_runner_logs_warning_without_traceback(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
) -> None:
    """A runner that dropped again before resolution is a WARNING, not an ERROR."""
    from omnigent.errors import OmnigentError

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_offline_test"
    conv_ids = _bind_sessions(db_uri, runner_id, count=2)
    connection = _attach_live_connection(app, monkeypatch, runner_id)
    calls: list[str] = []

    def _raise_offline(conv_id: str, **_kwargs: object) -> object:
        calls.append(conv_id)
        raise OmnigentError(
            f"runner {runner_id!r} is offline for conversation {conv_id!r}",
            code=code,
        )

    app.state.runner_router.client_for_session_resources = _raise_offline  # type: ignore[assignment]

    with caplog.at_level(logging.INFO, logger="omnigent.server.app"):
        await captured["callback"](runner_id, connection)  # type: ignore[operator]

    assert sorted(calls) == sorted(conv_ids)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    offline = [
        r
        for r in caplog.records
        if getattr(r, "event_name", "") == "runner_reconnect_client_offline"
    ]
    assert len(offline) == 2
    assert all(r.levelno == logging.WARNING and r.exc_info is None for r in offline)


@pytest.mark.asyncio
async def test_on_runner_connect_other_resolve_error_keeps_exception(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Non-offline OmnigentError codes still log ERROR with a traceback."""
    from omnigent.errors import ErrorCode, OmnigentError

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_not_found_test"
    _bind_sessions(db_uri, runner_id)
    connection = _attach_live_connection(app, monkeypatch, runner_id)

    def _raise_not_found(conv_id: str, **_kwargs: object) -> object:
        raise OmnigentError("conversation not found", code=ErrorCode.NOT_FOUND)

    app.state.runner_router.client_for_session_resources = _raise_not_found  # type: ignore[assignment]

    with caplog.at_level(logging.INFO, logger="omnigent.server.app"):
        await captured["callback"](runner_id, connection)  # type: ignore[operator]

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "Failed to resolve runner client" in errors[0].getMessage()
    assert errors[0].exc_info is not None


async def _reconnect_with_initialize(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    initialize: Callable[..., Awaitable[httpx.Response]],
) -> list[logging.LogRecord]:
    """Run one reconnect whose session initialization is *initialize*."""
    from omnigent.runner.routing import RoutedRunner

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_reassign_test"
    _bind_sessions(db_uri, runner_id)
    connection = _attach_live_connection(app, monkeypatch, runner_id)
    routed = RoutedRunner(runner_id=runner_id, client=object())  # type: ignore[arg-type]
    app.state.runner_router.client_for_session_resources = lambda *_a, **_k: routed  # type: ignore[assignment]
    monkeypatch.setattr(app.state.runner_session_initializer, "initialize", initialize)

    with caplog.at_level(logging.INFO, logger="omnigent.server.app"):
        await captured["callback"](runner_id, connection)  # type: ignore[operator]
    return [r for r in caplog.records if r.name == "omnigent.server.app"]


@pytest.mark.asyncio
async def test_on_runner_connect_defers_idle_tree_initialization_until_demand(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle trees attach on reconnect without starting runner runtimes."""
    from omnigent.entities import Conversation
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.routes._sessions.orchestration import (
        _ensure_runner_session_initialized,
    )

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_idle_reconnect_test"
    idle_id, archived_id, active_parent_id, orphan_parent_id = _bind_sessions(
        db_uri, runner_id, count=4
    )
    store = SqlAlchemyConversationStore(db_uri)
    idle = store.get_conversation(idle_id)
    archived = store.get_conversation(archived_id)
    active_parent = store.get_conversation(active_parent_id)
    orphan_parent = store.get_conversation(orphan_parent_id)
    assert idle is not None and archived is not None
    assert active_parent is not None and orphan_parent is not None
    store.set_session_live_status(idle.id, "idle")
    store.set_session_live_status(archived.id, "running")
    store.update_conversation(archived.id, archived=True)
    store.set_session_live_status(active_parent.id, "idle")
    active_child = store.create_conversation(
        agent_id=active_parent.agent_id,
        runner_id=runner_id,
        kind="sub_agent",
        parent_conversation_id=active_parent.id,
    )
    store.set_session_live_status(active_child.id, "running")
    store.set_session_live_status(orphan_parent.id, "idle")
    idle_child = store.create_conversation(
        agent_id=orphan_parent.agent_id,
        runner_id=runner_id,
        kind="sub_agent",
        parent_conversation_id=orphan_parent.id,
    )
    store.set_session_live_status(idle_child.id, "idle")
    orphan = store.create_conversation(
        agent_id=orphan_parent.agent_id,
        runner_id="offline_runner",
        kind="sub_agent",
        parent_conversation_id=idle_child.id,
    )
    store.set_session_live_status(orphan.id, "running")
    connection = _attach_live_connection(app, monkeypatch, runner_id)
    monkeypatch.setattr(
        app.state.tunnel_registry, "get", lambda rid: connection if rid == runner_id else None
    )
    routed = RoutedRunner(runner_id=runner_id, client=object())  # type: ignore[arg-type]
    app.state.runner_router.client_for_session_resources = lambda *_a, **_k: routed  # type: ignore[assignment]
    initialized: list[tuple[str, bool]] = []

    async def _initialize(conv: Conversation, *_a: object, **kwargs: object) -> httpx.Response:
        initialized.append((conv.id, bool(kwargs.get("suppress_recovery_turn"))))
        return httpx.Response(
            201,
            json={"session_init_protocol_version": 2, "terminal_ready": True},
            request=httpx.Request("POST", "http://runner/v1/sessions"),
        )

    async def _noop_async(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(app.state.runner_session_initializer, "initialize", _initialize)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay_ready", _noop_async)

    await captured["callback"](runner_id, connection)  # type: ignore[operator]

    assert set(initialized) == {
        (active_parent.id, False),
        (orphan_parent.id, False),
        (active_child.id, False),
        (idle_child.id, True),
        (orphan.id, False),
    }
    initialized_ids = [session_id for session_id, _ in initialized]
    assert initialized_ids.index(active_parent.id) < initialized_ids.index(active_child.id)
    assert initialized_ids.index(orphan_parent.id) < initialized_ids.index(idle_child.id)
    assert initialized_ids.index(idle_child.id) < initialized_ids.index(orphan.id)
    assert store.get_conversation(orphan.id).runner_id == runner_id  # type: ignore[union-attr]

    refreshed_idle = store.get_conversation(idle.id)
    assert refreshed_idle is not None
    initialized_on_demand = await _ensure_runner_session_initialized(
        idle.id,
        refreshed_idle,
        routed.client,
        store,
        app.state.runner_session_initializer,
        suppress_recovery_turn=True,
        require_success=True,
    )

    assert initialized_on_demand is True
    assert initialized[-1] == (idle.id, True)
    assert all(session_id != archived.id for session_id, _ in initialized)


@pytest.mark.asyncio
async def test_on_runner_connect_logs_deferred_init_event_for_idle_and_archived(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reconnect logs runner_session_init_deferred event with reason for idle/archived sessions."""
    from omnigent.entities import Conversation
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_routes

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_deferred_event_test"
    idle_id, archived_id, active_id = _bind_sessions(db_uri, runner_id, count=3)
    store = SqlAlchemyConversationStore(db_uri)
    idle = store.get_conversation(idle_id)
    archived = store.get_conversation(archived_id)
    active = store.get_conversation(active_id)
    assert idle is not None and archived is not None and active is not None
    store.set_session_live_status(idle.id, "idle")
    store.set_session_live_status(archived.id, "running")
    store.update_conversation(archived.id, archived=True)
    store.set_session_live_status(active.id, "running")
    connection = _attach_live_connection(app, monkeypatch, runner_id)
    monkeypatch.setattr(
        app.state.tunnel_registry, "get", lambda rid: connection if rid == runner_id else None
    )
    routed = RoutedRunner(runner_id=runner_id, client=object())  # type: ignore[arg-type]
    app.state.runner_router.client_for_session_resources = lambda *_a, **_k: routed  # type: ignore[assignment]

    async def _initialize(conv: Conversation, *_a: object, **_k: object) -> httpx.Response:
        return httpx.Response(
            201,
            json={"session_init_protocol_version": 2, "terminal_ready": True},
            request=httpx.Request("POST", "http://runner/v1/sessions"),
        )

    async def _noop_async(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(app.state.runner_session_initializer, "initialize", _initialize)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay_ready", _noop_async)

    with caplog.at_level(logging.INFO):
        await captured["callback"](runner_id, connection)  # type: ignore[operator]

    deferred_events = [
        r
        for r in caplog.records
        if r.name == "omnigent.server.app"
        and getattr(r, "event_name", "") == "runner_session_init_deferred"
    ]
    # Check we have events for idle and archived sessions, but not active
    assert len(deferred_events) == 2
    messages = {r.getMessage() for r in deferred_events}
    # Verify both idle and archived session IDs appear in the logs with the right reason
    assert any(f"session={idle.id}" in msg and "reason=idle" in msg for msg in messages)
    assert any(f"session={archived.id}" in msg and "reason=archived" in msg for msg in messages)
    # Verify active session does not have a deferred event
    assert not any(f"session={active.id}" in msg for msg in messages)
    decisions = {
        record.session_id: record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_session_init_decision"
    }
    assert decisions[idle.id]["decision"] == "defer"
    assert decisions[idle.id]["reason"] == "idle"
    assert decisions[idle.id]["live_status"] == "idle"
    assert decisions[idle.id]["pending_elicitation_count"] == 0
    assert decisions[idle.id]["has_last_task_error"] is False
    assert decisions[archived.id]["reason"] == "archived"
    assert decisions[archived.id]["archived"] is True
    assert decisions[active.id]["decision"] == "initialize_now"
    for attrs in decisions.values():
        assert attrs["runner_generation"] == 1
        assert attrs["runner_id"] == runner_id
        assert attrs["init_trigger"] == "runner_connect"
        assert "server_commit_sha" in attrs


@pytest.mark.asyncio
async def test_on_runner_connect_rewrites_pending_count_written_by_another_replica(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconnect repairs the stored pending count even after this replica wrote the same value.

    This replica stored 0, then another replica stored a prompt that this replica's
    index does not hold. Skipping the repair because it repeats this replica's last
    write leaves the session list counting a prompt nobody can answer. A stale child
    on the same runner is repaired too, rather than holding back its parent's repair.
    """
    from omnigent.entities import Conversation
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_routes

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_pending_repair_test"
    (session_id,) = _bind_sessions(db_uri, runner_id)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_session_live_status(session_id, "idle")

    async def stored_count(conversation_id: str) -> int | None:
        # One worker applies live-state writes in order, so this lands after them.
        await asyncio.wrap_future(session_live_state.submit("test barrier", lambda: None))
        conv = store.get_conversation(conversation_id)
        assert conv is not None
        return conv.pending_elicitation_count

    session_live_state.persist_pending_count(session_id, 0)
    assert await stored_count(session_id) == 0
    store.set_pending_elicitation_count(session_id, 1)
    parent = store.get_conversation(session_id)
    assert parent is not None
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=parent.agent_id,
        runner_id=runner_id,
    )
    store.set_pending_elicitation_count(child.id, 1)

    connection = _attach_live_connection(app, monkeypatch, runner_id)
    routed = RoutedRunner(runner_id=runner_id, client=object())  # type: ignore[arg-type]
    app.state.runner_router.client_for_session_resources = lambda *_a, **_k: routed  # type: ignore[assignment]

    async def _initialize(conv: Conversation, *_a: object, **_k: object) -> httpx.Response:
        return httpx.Response(
            201,
            json={"session_init_protocol_version": 2, "terminal_ready": True},
            request=httpx.Request("POST", "http://runner/v1/sessions"),
        )

    async def _noop_async(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(app.state.runner_session_initializer, "initialize", _initialize)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay_ready", _noop_async)

    await captured["callback"](runner_id, connection)  # type: ignore[operator]

    assert await stored_count(session_id) == 0
    assert await stored_count(child.id) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_read", ["list_child_conversation_ids_page", "get_conversations"])
async def test_on_runner_connect_attaches_sessions_when_child_scan_fails(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_read: str,
) -> None:
    from omnigent.entities import Conversation
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    app, captured = _build_minimal_app(db_uri, tmp_path, monkeypatch)
    runner_id = "runner_scan_failure_test"
    root_id, other_id = _bind_sessions(db_uri, runner_id, count=2)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_session_live_status(root_id, "idle")
    store.set_session_live_status(other_id, "idle")
    orphan = store.create_conversation(
        agent_id=store.get_conversation(root_id).agent_id,  # type: ignore[union-attr]
        runner_id="offline_runner",
        kind="sub_agent",
        parent_conversation_id=root_id,
    )
    connection = _attach_live_connection(app, monkeypatch, runner_id)
    routed = RoutedRunner(runner_id=runner_id, client=object())  # type: ignore[arg-type]
    app.state.runner_router.client_for_session_resources = lambda *_a, **_k: routed  # type: ignore[assignment]
    attached: list[str] = []
    initialized: list[str] = []
    monkeypatch.setattr(
        sessions_routes,
        "_ensure_runner_relay",
        lambda session_id, *_a, **_k: attached.append(session_id),
    )

    async def _initialize(conv: Conversation, *_a: object, **_k: object) -> httpx.Response:
        initialized.append(conv.id)
        return httpx.Response(201, request=httpx.Request("POST", "http://runner/v1/sessions"))

    monkeypatch.setattr(app.state.runner_session_initializer, "initialize", _initialize)
    original = getattr(SqlAlchemyConversationStore, failed_read)
    failed = False

    def _fail_once(self: SqlAlchemyConversationStore, *args: object, **kwargs: object) -> object:
        nonlocal failed
        if not failed and (
            failed_read != "get_conversations"
            or (isinstance(args[0], list) and orphan.id in args[0])
        ):
            failed = True
            raise RuntimeError("child scan unavailable")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, failed_read, _fail_once)
    await captured["callback"](runner_id, connection)  # type: ignore[operator]

    assert failed
    assert set(attached) == {root_id, other_id}
    assert set(initialized) == {root_id, other_id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ConnectionError("tunnel closed"), httpx.ConnectError("tunnel closed")],
)
async def test_on_runner_connect_reassign_transport_loss_logs_warning(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Transport loss while re-assigning is a WARNING without a traceback."""

    async def _initialize(*_a: object, **_k: object) -> httpx.Response:
        raise error

    records = await _reconnect_with_initialize(db_uri, tmp_path, monkeypatch, caplog, _initialize)
    assert not [r for r in records if r.levelno >= logging.ERROR]
    [lost] = [
        r
        for r in records
        if getattr(r, "event_name", "") == "runner_reconnect_reassign_lost_tunnel"
    ]
    assert lost.levelno == logging.WARNING
    assert lost.exc_info is None


@pytest.mark.asyncio
async def test_on_runner_connect_reassign_agent_removed_is_not_an_error(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 410 removed-agent response returns quietly."""
    from omnigent.errors import ErrorCode

    async def _initialize(*_a: object, **_k: object) -> httpx.Response:
        return httpx.Response(
            410,
            json={"error": ErrorCode.SESSION_AGENT_MISSING},
            request=httpx.Request("POST", "http://runner/v1/sessions"),
        )

    records = await _reconnect_with_initialize(db_uri, tmp_path, monkeypatch, caplog, _initialize)
    assert not [r for r in records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "level"),
    [(503, logging.WARNING), (404, logging.WARNING), (500, logging.ERROR)],
)
async def test_on_runner_connect_reassign_http_status_levels(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    level: int,
) -> None:
    """Transient statuses warn; unexpected ones stay ERROR with status and body."""

    async def _initialize(*_a: object, **_k: object) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": "runner said no"},
            request=httpx.Request("POST", "http://runner/v1/sessions"),
        )

    records = await _reconnect_with_initialize(db_uri, tmp_path, monkeypatch, caplog, _initialize)
    [row] = [
        r for r in records if getattr(r, "event_name", "") == "runner_reconnect_reassign_rejected"
    ]
    assert row.levelno == level
    assert row.exc_info is None
    assert f"HTTP {status}: runner said no" in row.getMessage()


@pytest.mark.asyncio
async def test_info_publishes_the_picker_curation(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """``GET /v1/info`` carries both keys as configured, so the web picker can act on them."""
    app = _build_branding_app(
        db_uri,
        tmp_path,
        "picker",
        server_config={
            "restrict_to_agent_names": ["polly", "claude-native-ui"],
            "default_agent_name": "polly",
        },
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/v1/info")

    assert resp.status_code == 200
    assert resp.json()["picker"] == {
        "restrict_to_agent_names": ["polly", "claude-native-ui"],
        "default_agent_name": "polly",
    }


@pytest.mark.parametrize(
    ("names", "expected", "absent"),
    [
        # A mistyped name is called out; the real one next to it is not.
        (("polly", "pollly"), ["matching no server agent: pollly"], ["matches no agent"]),
        # A user's own agent can still match, so the picker is not promised empty.
        (("nope",), ["matches no agent this server offers (nope)"], ["will be empty"]),
        # OMNIGENT_SEEDED_AGENTS wins: a suppressed agent is seeded but never offered.
        (
            ("polly", "debby"),
            ["OMNIGENT_SEEDED_AGENTS leaves out", ": debby"],
            ["matches no agent"],
        ),
        (
            ("debby", "nope"),
            ["leaves out, so New Chat will not offer them: debby", "(debby, nope)"],
            ["matching no server agent"],
        ),
    ],
    ids=["typo", "unknown only", "suppressed", "nothing offered"],
)
def test_picker_restriction_warning_names_the_agents_new_chat_cannot_offer(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    names: tuple[str, ...],
    expected: list[str],
    absent: list[str],
) -> None:
    """Startup names the restricted agents that are unknown or hidden by the env var."""
    from omnigent.db.utils import builtin_agent_id
    from omnigent.server.server_config import PickerCuration

    agent_store = SqlAlchemyAgentStore(db_uri)
    for name in ("polly", "debby"):
        agent_store.create(builtin_agent_id(name), name=name, bundle_location=f"test:///{name}")

    with caplog.at_level(logging.WARNING, logger="omnigent.server.app"):
        server_app._warn_on_empty_picker_restriction(
            agent_store,
            PickerCuration(restrict_to_agent_names=names),
            suppressed_agent_names=frozenset({"debby"}),
        )

    for text in expected:
        assert text in caplog.text
    for text in absent:
        assert text not in caplog.text


@pytest.mark.parametrize("mode", ["snapshot", "off", "on"])
async def test_mcp_launch_gate_and_hidden_info(db_uri, runtime_init, tmp_path, monkeypatch, mode):
    monkeypatch.setenv(
        "OMNIGENT_FEATURES",
        "mcp_disabled_servers,mcp_disabled_servers_claude,mcp_disabled_servers_codex",
    )
    gate = {
        "snapshot": None,
        "off": False,
        "on": True,
    }[mode]
    app = _build_branding_app(db_uri, tmp_path, f"mcp-{mode}", mcp_disabled_servers=gate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        info = (await client.get("/v1/info")).json()
    assert "mcp_disabled_servers_enabled" not in info
    assert not any(name.startswith("mcp_disabled_servers") for name in info["features"])
    activation = app.state.host_registry.mcp_disabled_servers_active_harnesses
    first, second = activation(), activation()
    enabled = ["claude", "codex"]
    assert (first, second) == {
        "snapshot": (enabled, enabled),
        "off": (None, None),
        "on": (enabled, enabled),
    }[mode]
