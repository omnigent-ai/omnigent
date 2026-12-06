"""Real queue and transport grids guard lost acknowledgements and tenant isolation."""

import asyncio
import contextvars
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.planes.inprocess import InProcessTurnDelivery
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init
from tests.server.test_factory_lifecycle import _app

TOKEN = "plane-test-token"
PROJECT = "a" * 32
WORKSPACE = 41
FIXTURE_HASHES = {
    "projects-changed.request.json": (
        "dabed1f341b900030fb93f7bb0536ad8fbf312f374adee1741fbe5a902e40310"
    ),
    "projects-changed.reply.json": (
        "ca3d163bab055381827226140568f3bef7eaac187cebd76878e0b63e9e442356"
    ),
    "turn-delivering.reply.json": (
        "744a8a80d3788412cbbca4c665e200ef481fffedc629c760c022899d9acae381"
    ),
    "turn-delivering.request.json": (
        "7268bcfd93d45a869a57da2430e8daf892eab9062bede51f621c224980f42d6f"
    ),
    "turn-saved.reply.json": ("8637a522598b740766499085b11f803ab9bc4aa42e7c5d044a7ca556e3e94872"),
    "turn-saved.request.json": (
        "7268bcfd93d45a869a57da2430e8daf892eab9062bede51f621c224980f42d6f"
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize(
    "target,expected",
    [
        ("local", True),
        ("remote", True),
        ("offline", None),
        ("stored-decode", None),
        ("other-project", False),
        ("archived", False),
        ("no-agent", False),
        ("other-workspace", False),
        ("missing", False),
    ],
)
async def test_delivery_acceptance_grid(
    runtime_init: None, db_uri: str, tmp_path: Path, form: str, target: str, expected: bool | None
) -> None:
    # Acknowledgements can arrive after persistence; real retries must not duplicate input.
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        conv = store.create_conversation(
            project_id=PROJECT,
            agent_id=None if target == "no-agent" else uuid.uuid4().hex,
            runner_id="plane-runner",
        )
        if target == "archived":
            store.update_conversation(conv.id, archived=True)
        if target == "remote":
            store.touch_runner_liveness(["plane-runner"], int(time.time()))
        if target == "stored-decode":
            # Version-skewed stored enums must not become terminal request refusals.
            from omnigent.db.db_models import SqlConversationMetadata

            with store._session_immediate("future_live_status") as session:
                meta = session.get(SqlConversationMetadata, (WORKSPACE, conv.id))
                assert meta is not None
                meta.live_status = 32767
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory", host_sharded=True)
        app.state.session_inputs = inputs
        app.state.tunnel_registry = (
            {"plane-runner": object()}
            if target in ("local", "other-project", "archived", "no-agent")
            else {}
        )
        SqlAlchemyProjectStore(db_uri).create(PROJECT, "Delivery project", None)
        app.state.factory.settings.update(PROJECT, actor_user_id=None, changes={"enabled": True})
        request = TurnDeliveryRequest(
            workspace_id=WORKSPACE if target != "other-workspace" else WORKSPACE + 1,
            project_id=PROJECT if target != "other-project" else "b" * 32,
            stable_id="c" * 32,
            text="A saved turn",
            user_id=None,
            automatic="ticket_update",
        )
        session_id = "d" * 32 if target == "missing" else conv.id
        try:
            if form == "http":
                from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
                from omnigent.planes.http_client import HttpTurnDelivery

                internal = create_session_plane_app(app, auth=SharedTokenAuth(TOKEN))
                delivery = HttpTurnDelivery(
                    token=TOKEN,
                    transport=httpx.ASGITransport(app=internal, raise_app_exceptions=False),
                )
            else:
                delivery = InProcessTurnDelivery(app, inputs)
            if form == "inprocess" and target == "stored-decode":
                with pytest.raises(ValueError):
                    await delivery.deliver(session_id, request)
                assert store.list_pending_inputs(conv.id) == []
                return
            for _ in range(2):
                assert await delivery.deliver(session_id, request) is expected
            if form == "http":
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=internal, raise_app_exceptions=False),
                    base_url="http://plane",
                ) as raw:
                    response = await raw.post(
                        f"/internal/v1/sessions/{session_id}/turns",
                        json=request.model_dump(),
                        headers={"X-Omnigent-Plane-Token": TOKEN},
                    )
                assert response.headers["X-Omnigent-Plane-Api"] == "1.0"
                assert response.status_code == (
                    200 if expected else 404 if expected is False else 503
                )
                if expected is not True:
                    assert response.json()["code"] == ("gone" if expected is False else "retry")
            pending = store.list_pending_inputs(conv.id)
            assert len(pending) == int(expected is True)
            if expected:
                assert pending[0].id == request.stable_id
                assert pending[0].data.startup_options.automatic == "ticket_update"
            if form == "http":
                await delivery.aclose()
        finally:
            await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,refresh_enabled",
    [
        ("/internal/v1/sessions/missing/turns", None),
        ("/internal/v1/users/pilot@example.com/projects-changed", True),
        ("/internal/v1/users/__all__/projects-changed", True),
        ("/internal/v1/users/other@example.com/projects-changed", False),
    ],
)
async def test_authentication_precedes_body_and_workspace_queries(
    db_uri: str, path: str, refresh_enabled: bool | None
) -> None:
    # Malformed bodies and foreign tenant IDs must not trigger reads before authentication.
    from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app

    store = SqlAlchemyConversationStore(db_uri)
    inputs = ManagedStartupInputs(store, HostRegistry())
    app = SimpleNamespace(
        state=SimpleNamespace(
            session_inputs=inputs, feature_flags=FeatureFlags(frozenset({Feature.FACTORY}))
        )
    )
    internal = create_session_plane_app(app, auth=SharedTokenAuth(TOKEN))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=internal), base_url="http://plane"
    ) as client:
        for token in (None, "wrong-token"):
            with recorded_statements(db_uri) as statements:
                response = await client.post(
                    path,
                    content=b"not json",
                    headers={} if token is None else {"X-Omnigent-Plane-Token": token},
                )
            assert response.status_code == 401
            assert response.json()["code"] == "unauthorized"
            assert response.headers["X-Omnigent-Plane-Api"] == "1.0"
            assert statements == []
        response = await client.post(
            "/internal/v1/missing", headers={"X-Omnigent-Plane-Token": TOKEN}
        )
        assert response.status_code == 404 and response.json()["code"] == "not_found"
        assert response.headers["X-Omnigent-Plane-Api"] == "1.0"
        app.state.feature_flags = FeatureFlags()
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                path,
                json={"workspace_id": 41},
                headers={"X-Omnigent-Plane-Token": TOKEN},
            )
        assert response.status_code == 404 and response.json()["code"] == "gone"
        assert statements == []

        class WorkspaceFlags(FeatureFlags):
            def may_be_enabled(self, feature: Feature) -> bool:
                return feature is Feature.FACTORY and current_workspace_id() != WORKSPACE + 1

            def enabled(self, feature: Feature) -> bool:
                return feature is Feature.FACTORY and current_workspace_id() == WORKSPACE

        app.state.feature_flags = WorkspaceFlags()
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                path,
                json={
                    "workspace_id": WORKSPACE + 1,
                    "project_id": PROJECT,
                    "stable_id": "c" * 32,
                    "text": "Disabled workspace",
                    "user_id": None,
                },
                headers={"X-Omnigent-Plane-Token": TOKEN},
            )
        assert response.status_code == 404 and statements == []

        if refresh_enabled is not None:
            # A separate process has no sender identity; shared-stream keys are not identities.
            from tests.server.routes.test_projects_crud import (
                _collect_discovery_events,
                _wait_for_events,
            )
            from tests.server.test_factory_feature_gate import _AllowlistFlags, _current_user

            class RefreshFlags(_AllowlistFlags):
                def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
                    if feature is Feature.FACTORY and user_id is None:
                        return True
                    return super().enabled_for(feature, user_id)

            app.state.feature_flags = RefreshFlags()
            user_key = path.split("/")[-2]
            sender = _current_user.set("pilot@example.com")
            try:
                assert app.state.feature_flags.enabled(Feature.FACTORY)
                with workspace_scope(WORKSPACE):
                    async with _collect_discovery_events(user_key) as events:
                        with recorded_statements(db_uri) as statements:
                            response = await asyncio.create_task(
                                client.post(
                                    path,
                                    json={"workspace_id": WORKSPACE},
                                    headers={"X-Omnigent-Plane-Token": TOKEN},
                                ),
                                context=contextvars.Context(),
                            )
                        assert response.status_code == (200 if refresh_enabled else 404)
                        assert response.headers["X-Omnigent-Plane-Api"] == "1.0"
                        assert statements == []
                        if refresh_enabled:
                            await _wait_for_events(events, 1)
                            assert events == [{"type": "projects_changed"}]
                        else:
                            assert response.json()["code"] == "gone" and events == []
            finally:
                _current_user.reset(sender)


@pytest.mark.asyncio
async def test_golden_requests_and_replies(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    # Frozen wire examples catch skew that a same-version round trip conceals.
    from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
    from omnigent.planes.http_client import HttpTurnDelivery

    fixtures = Path(__file__).parent / "fixtures" / "v1"
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory", host_sharded=True)
        app.state.session_inputs = inputs
        app.state.tunnel_registry = {}
        SqlAlchemyProjectStore(db_uri).create(PROJECT, "Golden project", None)
        app.state.factory.settings.update(PROJECT, actor_user_id=None, changes={"enabled": True})
        internal = create_session_plane_app(app, auth=SharedTokenAuth(TOKEN))
        try:
            for file in sorted(fixtures.glob("*.request.json")):
                wire = json.loads(file.read_text())
                reply = json.loads(
                    file.with_name(file.name.replace(".request", ".reply")).read_text()
                )
                if file.name.startswith("projects-changed"):
                    from urllib.parse import quote

                    from omnigent.planes.api import UserProjectsChangedRequest
                    from omnigent.planes.http_client import HttpUserProjectEvents
                    from tests.server.routes.test_projects_crud import (
                        _collect_discovery_events,
                        _wait_for_events,
                    )

                    # ASGI decodes escaped separators before matching the identity route.
                    for user_id in ("alice@example.com", ".", "..", "a/b+%?#@example.test"):
                        # Encode dots explicitly so this raw fixture request keeps its segments.
                        encoded_id = quote(user_id, safe="").replace(".", "%2E")
                        path = f"/internal/v1/users/{encoded_id}/projects-changed"
                        async with _collect_discovery_events(user_id) as events:
                            async with HttpUserProjectEvents(
                                token=TOKEN, transport=httpx.ASGITransport(app=internal)
                            ) as client:
                                await client.projects_changed(
                                    user_id,
                                    UserProjectsChangedRequest.model_validate(wire),
                                )
                            await _wait_for_events(events, 1)
                            assert events == [{"type": "projects_changed"}]
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=internal),
                                base_url="http://plane",
                            ) as raw:
                                response = await raw.post(
                                    path,
                                    json={**wire, "future_optional": True},
                                    headers={
                                        "X-Omnigent-Plane-Token": TOKEN,
                                        "X-Workspace-Id": "999",
                                    },
                                )
                            assert response.status_code == 200 and response.json() == reply
                            assert response.headers["X-Omnigent-Plane-Api"] == "1.0"
                            await _wait_for_events(events, 2)
                            assert events == [{"type": "projects_changed"}] * 2
                    continue
                local = reply["result"] == "delivering"
                conv = store.create_conversation(
                    project_id=PROJECT, agent_id=uuid.uuid4().hex, runner_id="golden-" + file.stem
                )
                if local:
                    app.state.tunnel_registry[conv.runner_id] = object()
                else:
                    store.touch_runner_liveness([conv.runner_id], int(time.time()))
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=internal), base_url="http://plane"
                ) as raw:
                    response = await raw.post(
                        f"/internal/v1/sessions/{conv.id}/turns",
                        json={**wire, "future_optional": True},
                        headers={"X-Omnigent-Plane-Token": TOKEN, "X-Workspace-Id": "999"},
                    )
                    assert response.status_code == 200 and response.json() == reply
                    assert response.headers["X-Omnigent-Plane-Api"] == "1.0"
                async with HttpTurnDelivery(
                    token=TOKEN, transport=httpx.ASGITransport(app=internal)
                ) as client:
                    assert (
                        await client.deliver(conv.id, TurnDeliveryRequest.model_validate(wire))
                        is True
                    )
                assert len(store.list_pending_inputs(conv.id)) == 1
        finally:
            await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected,budget",
    [
        ("timeout", None, 2),
        ("connection", None, 2),
        ("protocol", None, 2),
        ("decoding", None, 2),
        ("bare-404", None, 1),
        ("bare-409", None, 1),
        ("foreign-409", None, 1),
        ("wrong-conflict", None, 1),
        ("bare-422", None, 1),
        ("unknown-route", None, 1),
        ("foreign-version", None, 1),
        ("future-minor", False, 1),
        (503, None, 2),
        (401, None, 1),
        (403, None, 1),
        (404, False, 1),
        (409, True, 1),
        (422, False, 1),
        ("invalid-reply", None, 1),
    ],
)
async def test_transport_outcomes_are_bounded(
    failure: str | int, expected: bool | None, budget: int, caplog: pytest.LogCaptureFixture
) -> None:
    # The HTTP boundary can lose acknowledgements or credentials independently of storage.
    from omnigent.planes.http_client import HttpTurnDelivery

    attempts = []
    clock = [100.0]

    def server(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        assert request.extensions["timeout"]["read"] == 5.0
        if failure == "timeout":
            raise httpx.ReadTimeout("unconfirmed", request=request)
        if failure == "connection":
            raise httpx.ConnectError("unreachable", request=request)
        if failure == "protocol":
            raise httpx.RemoteProtocolError("Disconnected", request=request)
        if failure == "decoding":
            raise httpx.DecodingError("Invalid encoded response", request=request)
        if failure == "bare-404":
            return httpx.Response(404)
        if failure in ("bare-409", "foreign-409", "wrong-conflict"):
            return httpx.Response(
                409,
                headers={}
                if failure == "bare-409"
                else {"X-Omnigent-Plane-Api": "2.0" if failure == "foreign-409" else "1.0"},
                json={
                    "code": "error" if failure == "wrong-conflict" else "conflict",
                    "message": "test",
                },
            )
        if failure == "bare-422":
            return httpx.Response(422, json={"code": "invalid", "message": "test"})
        if failure in ("unknown-route", "foreign-version", "future-minor"):
            return httpx.Response(
                404,
                headers={
                    "X-Omnigent-Plane-Api": "2.0"
                    if failure == "foreign-version"
                    else "1.1"
                    if failure == "future-minor"
                    else "1.0"
                },
                json={
                    "code": "not_found" if failure == "unknown-route" else "gone",
                    "message": "test",
                },
            )
        if failure == "invalid-reply":
            return httpx.Response(200, json={"result": "unknown"})
        if failure == 200:
            return httpx.Response(200, json={"result": "saved"})
        return httpx.Response(
            int(failure),
            headers={"X-Omnigent-Plane-Api": "1.0"},
            json={
                "code": {404: "gone", 409: "conflict", 422: "invalid"}.get(failure, "error"),
                "message": "test",
            },
        )

    request = TurnDeliveryRequest(
        workspace_id=WORKSPACE,
        project_id=PROJECT,
        stable_id="c" * 32,
        text="Keep pending on uncertainty",
        user_id=None,
    )
    async with HttpTurnDelivery(
        token=TOKEN, transport=httpx.MockTransport(server), clock=lambda: clock[0]
    ) as client:
        assert await client.deliver("d" * 32, request) is expected
        assert len(attempts) == budget
        if failure in (401, 403):
            assert await client.deliver("d" * 32, request) is None
            assert len(attempts) == 1
            clock[0] += 59
            assert await client.deliver("d" * 32, request) is None
            assert len(attempts) == 1
            clock[0] += 1
            assert await client.deliver("d" * 32, request) is None
            assert len(attempts) == 2
            assert sum("authentication failed" in record.message for record in caplog.records) == 2
            failure = 200
            clock[0] += 60
            assert await client.deliver("d" * 32, request) is True
            assert len(attempts) == 3
    assert TOKEN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base,deployment,root",
    [
        ("", "direct", ""),
        ("/proxy/omni", "direct", ""),
        ("/internal", "direct", ""),
        ("", "root", "/edge"),
        ("", "root", "/internal"),
        ("", "mounted", "/edge"),
        ("/a/b", "composed", "/a"),
        ("/a", "composed", "/a/b"),
    ],
)
@pytest.mark.parametrize("paths", ["canonical", "raw", "public"])
async def test_public_app_refuses_private_paths_with_spa_and_prefix(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base: str,
    paths: str,
    deployment: str,
    root: str,
) -> None:
    # A static mount can expose private-looking paths even without an API route.
    from omnigent.server import app as app_module

    spa = tmp_path / "spa"
    spa.mkdir()
    (spa / "index.html").write_text("<html>Public shell</html>")
    (spa / "internal").mkdir()
    (spa / "internal" / "existing.txt").write_text("Must not serve")
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", spa)
    from urllib.parse import unquote

    from starlette.applications import Starlette
    from starlette.routing import Mount

    for flags in ("", "factory"):
        public = _app(db_uri, tmp_path, flags, base_path=base)
        server = Starlette(routes=[Mount(root, app=public)]) if deployment == "mounted" else public
        scope_root = root if deployment in ("root", "composed") else ""
        forwarded_root = "" if deployment == "composed" else root
        if paths == "public":
            # A reserved-looking deployment prefix must still serve public routes.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server, root_path=scope_root),
                base_url="http://public",
            ) as client:
                assert (await client.get(forwarded_root + base + "/")).status_code == 200
                response = await client.get(forwarded_root + base + "/v1/projects")
                assert response.status_code == 200 and response.json()["data"] == []
            continue
        variants = (
            ["/internal", "/internal/", "/internal/v1/sessions/x/turns", "/internal/existing.txt"]
            if paths == "canonical"
            else [
                "//internal/existing.txt",
                "/./internal/existing.txt",
                "/x/../internal/existing.txt",
                "/%69nternal/existing.txt",
                "/%2e/internal/existing.txt",
                "/x/%2e%2e/internal/existing.txt",
            ]
        )
        for prefix in {base} if base == "/internal" or deployment == "composed" else {"", base}:
            for path in variants:
                target = forwarded_root + prefix + path

                async def raw_app(scope, receive, send, *, target=target, server=server):
                    # Supply the decoded ASGI path directly, before a client can normalize it.
                    scope = dict(scope, path=unquote(target), raw_path=target.encode())
                    await server(scope, receive, send)

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=raw_app, root_path=scope_root),
                    base_url="http://public",
                ) as client:
                    for method in ("GET", "POST"):
                        with recorded_statements(db_uri) as statements:
                            response = await client.request(method, "/")
                        assert response.status_code == 404, target
                        assert response.json() == {"detail": "Not Found"}, target
                        assert statements == []


def test_v1_wire_fixtures_are_immutable() -> None:
    # Keep old-wire bytes fixed; breaking edits belong in a new version directory.
    import hashlib

    fixtures = Path(__file__).parent / "fixtures" / "v1"
    expected = FIXTURE_HASHES
    assert {
        file.name: hashlib.sha256(file.read_bytes()).hexdigest()
        for file in fixtures.glob("*.json")
    } == expected
