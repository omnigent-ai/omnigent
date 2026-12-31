"""Real queue and transport grids guard lost acknowledgements and tenant isolation."""

import json
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.planes.api import (
    PLANE_API_HEADER,
    PLANE_API_VERSION,
    RoleSessionRequest,
    SessionInterruptRequest,
    TurnDeliveryRequest,
)
from omnigent.planes.http_client import HttpTurnDelivery
from omnigent.planes.inprocess import InProcessTurnDelivery
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store import STUCK_NOTIFIED_LABEL_KEY, DeliveryClaim
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.factory_delivery import receipt_bucket
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.planes._fixtures import assert_fixture_hashes, fixture_pairs
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init
from tests.server.test_factory_lifecycle import _app

TOKEN = "plane-test-token"
PROJECT = "a" * 32
WORKSPACE = 41
FIXTURE_HASHES = {
    "role-created.request.json": (
        "509cfa78d832d93fa9476cfd4d3a903170ab0f419a3b0240e014626758cb08b8"
    ),
    "role-created.reply.json": "e89db14908e40f0cbec12af6680d82651c7377f5fbb1f6f29acf0327e400a7f4",
    "role-existing.request.json": (
        "30a74b4fb1da7e9a55d2897516b6bfdc3fcdf03a0f06f703dda697628630f6f7"
    ),
    "role-existing.reply.json": "aa34328c44b4a70786b4c189aeddb3a071fda964afc23b7af68680e77391ddf0",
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
    "withdraw-forwards.reply.json": (
        "8adab08c2a1f6ff667f7921cc52dfcd9d7cec8e1620e63883529b2c713b62aa2"
    ),
    "withdraw-forwards.request.json": (
        "8afb5b3507312c534e074670e7830fa60789d21f102a4cda8a00a0de88f65ee1"
    ),
}


@pytest.mark.asyncio
async def test_a_session_closed_after_an_earlier_delivery_is_refused_at_delivery(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    # The outbox may hold an answer read before the close; the delivery re-reads the session.
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        conv = store.create_conversation(
            project_id=PROJECT, agent_id=uuid.uuid4().hex, runner_id="plane-runner"
        )
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory,factory_digest_writes", host_sharded=True)
        app.state.session_inputs = inputs
        app.state.tunnel_registry = {"plane-runner": object()}
        SqlAlchemyProjectStore(db_uri).create(PROJECT, "Delivery project", None)
        app.state.factory.settings.update(PROJECT, actor_user_id=None, changes={"enabled": True})
        delivery = InProcessTurnDelivery(app, inputs)

        def request(stable_id: str) -> TurnDeliveryRequest:
            return TurnDeliveryRequest(
                workspace_id=WORKSPACE,
                project_id=PROJECT,
                stable_id=stable_id,
                text="A saved turn",
                user_id=None,
                automatic="ticket_update",
            )

        assert await delivery.deliver(conv.id, request("c" * 32)) is True
        store.set_labels(conv.id, {"omnigent.closed": "true"})
        assert await delivery.deliver(conv.id, request("e" * 32)) is False
        assert len(store.list_pending_inputs(conv.id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize(
    "target,expected,status,pending_count",
    [
        ("local", True, 200, 1),
        ("remote", True, 200, 0),
        ("collision-text", True, 409, 1),
        ("collision-author", True, 409, 0),
        ("claim", True, 200, 1),
        ("lost-claim", None, 503, 0),
        ("offline", None, 503, 0),
        ("stored-decode", None, 503, 0),
        ("other-project", False, 404, 0),
        ("archived", False, 404, 0),
        ("closed", False, 404, 0),
        ("no-agent", False, 404, 0),
        ("other-workspace", False, 404, 0),
        ("missing", False, 404, 0),
    ],
)
async def test_delivery_acceptance_grid(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    form: str,
    target: str,
    expected: bool | None,
    status: int,
    pending_count: int,
    monkeypatch: pytest.MonkeyPatch,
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
        if target == "closed":
            store.set_labels(conv.id, {"omnigent.closed": "true"})
        if target in {"remote", "claim", "lost-claim"} or target.startswith("collision-"):
            store.touch_runner_liveness(["plane-runner"], int(time.time()))
        if target == "stored-decode":
            # Version-skewed stored enums must not become terminal request refusals.
            from omnigent.db.db_models import SqlConversationMetadata

            with store._session_immediate("future_live_status") as session:
                meta = session.get(SqlConversationMetadata, (WORKSPACE, conv.id))
                assert meta is not None
                meta.live_status = 32767
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory,factory_digest_writes", host_sharded=True)
        app.state.session_inputs = inputs
        app.state.tunnel_registry = (
            {"plane-runner": object()}
            if target in ("local", "other-project", "archived", "closed", "no-agent")
            else {}
        )
        SqlAlchemyProjectStore(db_uri).create(PROJECT, "Delivery project", None)
        app.state.factory.settings.update(PROJECT, actor_user_id=None, changes={"enabled": True})
        request = TurnDeliveryRequest(
            workspace_id=WORKSPACE if target != "other-workspace" else WORKSPACE + 1,
            project_id=PROJECT if target != "other-project" else "b" * 32,
            stable_id="c" * 32,
            text="x" * 65_537 if target == "local" else "A saved turn",
            user_id="u" * 128 if target == "local" else None,
            automatic="ticket_update",
            label_keys=() if target == "closed" else None,
        )
        source = None
        pin = f"{request.stable_id}:{conv.id}"
        if target in {"claim", "lost-claim"}:
            # Real HTTP serialization must retain both the claim fence and label projection.
            source = store.create_conversation(project_id=PROJECT)
            store.set_labels(
                source.id, {STUCK_NOTIFIED_LABEL_KEY: pin if target == "claim" else "another-pin"}
            )
            store.set_labels(conv.id, {f"example.unrelated.{i}": "unused" for i in range(128)})
            request = request.model_copy(
                update={
                    "delivery_claim": DeliveryClaim(
                        source.id, STUCK_NOTIFIED_LABEL_KEY, pin, request.stable_id
                    ),
                    "label_keys": ("omnigent.closed",),
                }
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
            for attempt in range(2):
                if target == "local" and attempt:
                    request = request.model_copy(update={"user_id": "u" * 129})
                    expected, status = False, 422
                with recorded_statements(db_uri) as queries:
                    assert await delivery.deliver(session_id, request) is expected
                if source is not None or target == "remote":
                    for sql in queries:
                        if (
                            sql.lstrip().upper().startswith("SELECT")
                            and "conversation_labels" in sql
                        ):
                            normalized = (
                                " ".join(sql.lower().split()).replace('"', "").replace("`", "")
                            )
                            assert (
                                "conversation_labels.key in (" in normalized
                                or "conversation_labels.key =" in normalized
                            ), sql
                if attempt == 0 and target.startswith("collision-"):
                    if target == "collision-author":
                        from omnigent.entities.conversation import NewConversationItem
                        from omnigent.server import startup_inputs

                        [saved] = store.list_pending_inputs(conv.id)
                        store.append(
                            conv.id,
                            [
                                NewConversationItem(
                                    type="message",
                                    response_id="native-turn",
                                    stable_id=saved.id,
                                    replaces_pending_id=saved.id,
                                    data=saved.data,
                                    created_by=saved.created_by,
                                )
                            ],
                        )
                        assert await delivery.deliver(session_id, request) is True
                        large_id = "e" * 32
                        large_text = "x" * 1_000_000
                        store.append(
                            conv.id,
                            [
                                NewConversationItem(
                                    type="message",
                                    response_id="native-turn",
                                    stable_id=large_id,
                                    data=saved.data.model_copy(
                                        update={
                                            "content": [{"type": "input_text", "text": large_text}]
                                        }
                                    ),
                                    created_by=saved.created_by,
                                )
                            ],
                        )
                        loop_thread = threading.get_ident()
                        serialized_on_loop = []
                        dumps = json.dumps
                        comparison_threads = []
                        matches = startup_inputs.delivery_matches

                        def record_matches(
                            saved,
                            candidate,
                            comparison_threads=comparison_threads,
                            matches=matches,
                        ):
                            comparison_threads.append(threading.get_ident())
                            return matches(saved, candidate)

                        def record_dumps(
                            value,
                            *args,
                            loop_thread=loop_thread,
                            serialized_on_loop=serialized_on_loop,
                            dumps=dumps,
                            **kwargs,
                        ):
                            if threading.get_ident() == loop_thread and isinstance(value, list):
                                serialized_on_loop.append(True)
                            return dumps(value, *args, **kwargs)

                        with monkeypatch.context() as audit:
                            audit.setattr(json, "dumps", record_dumps)
                            audit.setattr(startup_inputs, "delivery_matches", record_matches)
                            assert (
                                await delivery.deliver(
                                    session_id, request.model_copy(update={"stable_id": large_id})
                                )
                                is True
                            )
                            assert (
                                await delivery.deliver(
                                    session_id,
                                    request.model_copy(
                                        update={"stable_id": large_id, "text": large_text}
                                    ),
                                )
                                is True
                            )
                        assert serialized_on_loop == []
                        assert comparison_threads and loop_thread not in comparison_threads
                        assert (
                            await delivery.deliver(
                                session_id,
                                request.model_copy(update={"user_id": "another@example.com"}),
                            )
                            is True
                        )
                        store.set_labels(conv.id, {"omnigent.closed": "true"})
                        status = 200
                    request = request.model_copy(
                        update={
                            "text": "Another message"
                            if target == "collision-text"
                            else request.text,
                            "user_id": "another@example.com"
                            if target == "collision-author"
                            else None,
                        }
                    )
                    expected = True
                if attempt == 0 and target == "remote":
                    assert store.transition_pending_input(
                        conv.id, request.stable_id, expected="in_progress", status=None
                    )
                    store.clear_runner_liveness("plane-runner")
                    # A previous receipt codec still acknowledges a saved, removed input.
                    import hashlib

                    from omnigent.db.db_models import LABEL_VALUE_MAX_LEN, SqlConversationLabel
                    from omnigent.stores.factory_delivery import reserve_receipt

                    previous_fingerprint = hashlib.sha256(
                        json.dumps(
                            [
                                request.user_id,
                                "user",
                                [{"type": "input_text", "text": request.text}],
                            ],
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ).digest()[:16]
                    with store._conv_session("restore_previous_receipt_codec") as session:
                        label = session.get(
                            SqlConversationLabel,
                            (WORKSPACE, conv.id, receipt_bucket(request.stable_id)),
                        )
                        assert label is not None
                        label.value, _ = reserve_receipt(
                            None,
                            request.stable_id,
                            previous_fingerprint,
                            int(time.time()),
                            LABEL_VALUE_MAX_LEN,
                        )
                    assert await delivery.deliver(session_id, request) is True
                    if form == "http":
                        response = await delivery._client.post(
                            f"/internal/v1/sessions/{session_id}/turns", json=request.model_dump()
                        )
                        assert (
                            response.status_code == 409 and response.json()["code"] == "conflict"
                        )
                    store.set_labels(conv.id, {"omnigent.closed": "true"})
            if target == "remote":
                for changed in (
                    {"text": "An incompatible retry"},
                    {"user_id": "another@example.com"},
                ):
                    assert (
                        await delivery.deliver(session_id, request.model_copy(update=changed))
                        is True
                    )
            if source is not None:
                assert store.get_conversation(source.id).labels[STUCK_NOTIFIED_LABEL_KEY] == (
                    request.stable_id if target == "claim" else "another-pin"
                )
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
                assert response.headers["X-Omnigent-Plane-Api"] == PLANE_API_VERSION
                assert response.status_code == status
                if status != 200:
                    assert (
                        response.json()["code"]
                        == {404: "gone", 409: "conflict", 422: "invalid", 503: "retry"}[status]
                    )
                    if status in (404, 422):
                        assert response.json()["delivery_refused"] is True
                    if status == 409:
                        assert "delivery_refused" not in response.json()
            pending = store.list_pending_inputs(conv.id)
            assert len(pending) == pending_count
            if pending:
                assert pending[0].id == request.stable_id
                assert pending[0].created_by == ("u" * 128 if target == "local" else None)
                assert pending[0].data.startup_options.automatic == "ticket_update"
            if target == "lost-claim":
                store.set_labels(source.id, {STUCK_NOTIFIED_LABEL_KEY: pin})
                assert await delivery.deliver(session_id, request) is True
                assert len(store.list_pending_inputs(conv.id)) == 1
                assert store.get_labels(source.id, (STUCK_NOTIFIED_LABEL_KEY,)) == {
                    STUCK_NOTIFIED_LABEL_KEY: request.stable_id
                }
            if target == "remote" and form == "http":
                key = receipt_bucket(request.stable_id)
                assert store.factory_delivery_saved(conv.id, request.stable_id)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.get(f"/v1/sessions/{conv.id}")
                assert response.status_code == 200, response.text
                assert key not in response.json()["labels"]
                fork = store.fork_conversation(conv.id)
                assert not store.factory_delivery_saved(fork.id, request.stable_id)
            if form == "http":
                await delivery.aclose()
        finally:
            await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/internal/v1/sessions/missing/turns",
        "/internal/v1/turns/withdraw-forwards",
        "/internal/v1/role-sessions",
        "/internal/v1/role-sessions/delegated",
    ],
)
async def test_authentication_precedes_body_and_workspace_queries(db_uri: str, path: str) -> None:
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
            assert response.headers["X-Omnigent-Plane-Api"] == PLANE_API_VERSION
            assert statements == []
        response = await client.post(
            "/internal/v1/missing", headers={"X-Omnigent-Plane-Token": TOKEN}
        )
        assert response.status_code == 404 and response.json()["code"] == "not_found"
        assert response.headers["X-Omnigent-Plane-Api"] == PLANE_API_VERSION
        app.state.feature_flags = FeatureFlags()
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                path,
                json={"workspace_id": 41},
                headers={"X-Omnigent-Plane-Token": TOKEN},
            )
        disabled_status = 503 if path.startswith("/internal/v1/role-sessions") else 404
        assert response.status_code == disabled_status
        assert response.json()["code"] == ("retry" if disabled_status == 503 else "gone")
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
                    "identity_id": "b" * 32,
                    "start_key": "b" * 32 + ":none",
                    "title": "Role",
                    "user_id": None,
                    "session_id": "d" * 32,
                    "binding_id": "e" * 32,
                },
                headers={"X-Omnigent-Plane-Token": TOKEN},
            )
        assert response.status_code == disabled_status and statements == []


@pytest.mark.asyncio
async def test_golden_requests_and_replies(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    # Frozen wire examples catch skew that a same-version round trip conceals.
    from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
    from omnigent.planes.http_client import HttpTurnDelivery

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
            for index, (wire, reply) in enumerate(fixture_pairs("turn-")):
                local = reply["result"] == "delivering"
                conv = store.create_conversation(
                    project_id=PROJECT, agent_id=uuid.uuid4().hex, runner_id=f"golden-{index}"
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
                    assert response.headers["X-Omnigent-Plane-Api"] == PLANE_API_VERSION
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
@pytest.mark.parametrize("form", ["inprocess", "http"])
async def test_both_planes_carry_a_persons_flag_to_the_held_turn_wake(
    runtime_init: None, db_uri: str, tmp_path: Path, form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a person's new turn reaches the wake flagged; automatic turns keep the old wire bytes.
    from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
    from omnigent.server import startup_inputs

    wakes: list[bool] = []
    monkeypatch.setattr(
        startup_inputs,
        "start_held_turn_wake",
        lambda *_args, person_authored, **_kwargs: wakes.append(person_authored),
    )
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        conv = store.create_conversation(project_id=PROJECT, agent_id=uuid.uuid4().hex)
        store.set_host_id(conv.id, "b" * 32, workspace="/held")
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory,factory_digest_writes")
        app.state.session_inputs = inputs
        SqlAlchemyProjectStore(db_uri).create(PROJECT, "Held project", None)
        app.state.factory.settings.update(PROJECT, actor_user_id=None, changes={"enabled": True})
        person = TurnDeliveryRequest(
            workspace_id=WORKSPACE,
            project_id=PROJECT,
            stable_id="c" * 32,
            text="Wake from the board",
            user_id=None,
            person_authored=True,
        )
        automatic = person.model_copy(update={"stable_id": "e" * 32, "person_authored": False})
        assert person.model_dump()["person_authored"] is True
        assert "person_authored" not in automatic.model_dump()
        delivery = (
            HttpTurnDelivery(
                token=TOKEN,
                transport=httpx.ASGITransport(
                    app=create_session_plane_app(app, auth=SharedTokenAuth(TOKEN))
                ),
            )
            if form == "http"
            else InProcessTurnDelivery(app, inputs)
        )
        try:
            for request in (person, person, automatic):
                assert await delivery.deliver(conv.id, request) is None
            assert [item.id for item in store.list_pending_inputs(conv.id)] == ["c" * 32, "e" * 32]
        finally:
            if isinstance(delivery, HttpTurnDelivery):
                await delivery.aclose()
            await inputs.shutdown()
    # The HTTP client resends a held turn's 503 once, as a duplicate of the saved turn.
    assert wakes == [True] + [False] * (2 if form == "inprocess" else 5)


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
        (422, None, 1),
        ("invalid-reply", None, 1),
        ("capacity-negative", None, 1),
        ("capacity-overlong", None, 1),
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
                    else "1.99"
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
        if failure in ("capacity-negative", "capacity-overlong"):
            return httpx.Response(
                429,
                headers={PLANE_API_HEADER: PLANE_API_VERSION},
                json={
                    "code": "capacity",
                    "message": "Full",
                    "retry_after": -1 if failure == "capacity-negative" else 10**9,
                },
            )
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
        if failure in ("capacity-negative", "capacity-overlong"):
            from omnigent.stores.factory_delivery import RECEIPT_MAX_AGE, FactoryDeliveryDeferred

            with pytest.raises(FactoryDeliveryDeferred) as deferred:
                await client.deliver("d" * 32, request)
            assert deferred.value.retry_after == (
                0 if failure == "capacity-negative" else RECEIPT_MAX_AGE
            )
            assert len(attempts) == budget
            return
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
            [
                "/internal",
                "/internal/",
                "/internal/v1/sessions/x/turns",
                "/internal/v1/turns/withdraw-forwards",
                "/internal/v1/projects/x/session-events",
                "/internal/v1/role-sessions",
                "/internal/existing.txt",
            ]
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
    for prefix in ("turn-", "role-", "withdraw-"):
        assert_fixture_hashes(
            prefix,
            {name: digest for name, digest in FIXTURE_HASHES.items() if name.startswith(prefix)},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,budget",
    [
        (401, 1),
        (403, 1),
        (404, 1),
        (409, 1),
        (422, 1),
        (503, 2),
        ("timeout", 2),
        ("invalid-reply", 1),
        ("bare-404", 1),
        ("bare-422", 1),
        ("bare-409", 1),
        ("future-major-409", 1),
        ("unexpected-code-409", 1),
        ("unknown-route-404", 1),
        ("unknown-route-405", 1),
        ("invalid-json-422", 1),
        ("future-major-404", 1),
        ("future-minor-422", 1),
        ("request-error", 2),
        ("discard", 0),
        ("delegation-probe-503", 0),
        ("delegation-malformed", 0),
        ("delegation-recovery", 3),
        ("delegation-gone", 1),
    ],
)
async def test_role_transport_failure_grid_preserves_the_claim(
    failure: int | str, budget: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Transport faults guard retry budgets and stable ids when acknowledgements are lost.
    from omnigent.planes.http_client import HttpRoleSessions

    attempts: list[str] = []
    probes = 0

    def server(request: httpx.Request) -> httpx.Response:
        nonlocal probes
        if request.method == "OPTIONS":
            probes += 1
            if failure == "delegation-probe-503" or (
                failure == "delegation-recovery" and probes == 2
            ):
                return httpx.Response(503)
            if failure == "delegation-recovery" and probes == 3:
                return httpx.Response(
                    404,
                    json={"code": "not_found", "message": "Old receiver"},
                    headers={PLANE_API_HEADER: PLANE_API_VERSION},
                )
            return httpx.Response(
                200,
                json=[] if failure == "delegation-malformed" else {"starter_authority": True},
                headers={PLANE_API_HEADER: PLANE_API_VERSION},
            )
        attempts.append(json.loads(request.content)["start_key"])
        if failure == "delegation-recovery":
            assert request.url.path == "/internal/v1/role-sessions/delegated"
            if len(attempts) == 1:
                raise httpx.ReadTimeout("Acknowledgement lost", request=request)
            if len(attempts) == 2:
                return httpx.Response(
                    404,
                    json={"code": "gone", "message": "Factory delivery is disabled"},
                    headers={PLANE_API_HEADER: PLANE_API_VERSION},
                )
            return httpx.Response(200, json={"session_id": "c" * 32, "joined": True})
        if failure == "delegation-gone":
            return httpx.Response(
                404,
                json={"code": "gone", "message": "Role no longer exists"},
                headers={
                    PLANE_API_HEADER: PLANE_API_VERSION,
                    "X-Omnigent-Role-Delegation": "1",
                },
            )
        if failure == "timeout":
            raise httpx.ReadTimeout("Acknowledgement lost", request=request)
        if failure == "invalid-reply":
            return httpx.Response(200, json={"unexpected": True})
        if failure == "request-error":
            raise httpx.DecodingError("Proxy decoding failed", request=request)
        status = failure if isinstance(failure, int) else int(failure.rsplit("-", 1)[-1])
        headers = {PLANE_API_HEADER: PLANE_API_VERSION}
        code = {404: "gone", 409: "conflict", 422: "invalid"}.get(status, "error")
        if str(failure).startswith("bare-"):
            headers = {}
        elif failure == "unexpected-code-409":
            code = "error"
        elif failure in {"unknown-route-404", "unknown-route-405"}:
            code = "not_found"
        elif failure == "invalid-json-422":
            return httpx.Response(status, content=b"invalid json", headers=headers)
        elif failure in {"future-major-404", "future-major-409"}:
            headers[PLANE_API_HEADER] = "2.0"
        elif failure == "future-minor-422":
            headers[PLANE_API_HEADER] = "1.99"
        return httpx.Response(status, json={"code": code, "message": "Refused"}, headers=headers)

    request = RoleSessionRequest(
        workspace_id=WORKSPACE,
        project_id=PROJECT,
        identity_id="b" * 32,
        start_key="b" * 32 + ":none",
        user_id="owner@example.com",
        title="Role",
        started_by="manager@example.com" if str(failure).startswith("delegation-") else None,
    )
    async with HttpRoleSessions(token=TOKEN, transport=httpx.MockTransport(server)) as client:
        if failure == "discard":
            # The split's intentional leftover must be counted without sending a delete.
            from opentelemetry import metrics
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import InMemoryMetricReader

            reader = InMemoryMetricReader()
            provider = MeterProvider(metric_readers=[reader])
            monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
            monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
            try:
                await client.discard("unused-session")
                data = reader.get_metrics_data()
                assert data is not None
                counters = {
                    metric.name: sum(point.value for point in metric.data.data_points)
                    for resource in data.resource_metrics
                    for scope in resource.scope_metrics
                    for metric in scope.metrics
                }
                assert counters["omnigent.planes.role_sessions.kept"] == 1
                assert attempts == []
            finally:
                provider.shutdown()
            return
        with pytest.raises(OmnigentError) as error:
            await client.create(request)
        assert error.value.code == {
            401: ErrorCode.FORBIDDEN,
            403: ErrorCode.FORBIDDEN,
            404: ErrorCode.NOT_FOUND,
            409: ErrorCode.CONFLICT,
            422: ErrorCode.INVALID_INPUT,
            "future-minor-422": ErrorCode.INVALID_INPUT,
            "unknown-route-404": ErrorCode.INVALID_INPUT,
            "unknown-route-405": ErrorCode.INVALID_INPUT,
            "delegation-malformed": ErrorCode.INVALID_INPUT,
            "delegation-gone": ErrorCode.NOT_FOUND,
        }.get(failure, ErrorCode.RUNNER_UNAVAILABLE)
        if failure in {"unknown-route-404", "unknown-route-405"}:
            assert "too old to start role sessions" in str(error.value)
        if failure in (401, 403):
            with pytest.raises(OmnigentError):
                await client.create(request)
        if failure == "delegation-recovery":
            with pytest.raises(OmnigentError) as recovering:
                await client.create(request, recovering=True)
            assert recovering.value.code == ErrorCode.RUNNER_UNAVAILABLE
            reply = await client.create(request, recovering=True)
            assert reply.session_id == "c" * 32 and reply.joined
            assert probes == 5
        elif failure == "delegation-probe-503":
            assert probes == 2
        elif failure == "delegation-malformed":
            assert probes == 1
    assert attempts == [request.start_key] * budget


async def _queue_forward(inputs: ManagedStartupInputs, session_id: str, binding: str) -> str:
    """Save a capped forward through *binding*, as the Slack forwarding route does."""
    from starlette.datastructures import Headers

    from omnigent.factory.session_messaging import forwarded_message, link_context
    from omnigent.server.auth import LEVEL_EDIT
    from omnigent.server.schemas import SessionEventInput

    text = forwarded_message(link_context(PROJECT, binding, "C0LINK"), "Please investigate.")
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": f"[Message from session {'9' * 32}]\n{text}"}
            ],
        },
    )
    saved = await inputs.enqueue(
        session_id,
        event,
        user_id=None,
        headers=Headers(),
        first=False,
        factory_level_cap=LEVEL_EDIT,
    )
    return saved.id


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize("target", ["lead", "other-project", "other-workspace"])
async def test_withdrawing_forwards_drops_only_that_links_unclaimed_forwards(
    runtime_init: None, db_uri: str, tmp_path: Path, form: str, target: str
) -> None:
    # A claimed input, one through another link or one in another tenant's session must
    # survive: dropping it would lose a running turn's cap or another sender's request.
    from omnigent.server.factory_turn_cap import entries
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL

    link, other_link = "e" * 32, "f" * 32
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        conv = store.create_conversation(project_id=PROJECT, agent_id=uuid.uuid4().hex)
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory", host_sharded=True)
        app.state.session_inputs = inputs
        delivery: InProcessTurnDelivery | HttpTurnDelivery | None = None
        try:
            claimed = await _queue_forward(inputs, conv.id, link)
            assert store.transition_pending_input(
                conv.id, claimed, expected="in_progress", status="incomplete"
            )
            waiting = await _queue_forward(inputs, conv.id, link)
            other = await _queue_forward(inputs, conv.id, other_link)
            if form == "http":
                from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app

                internal = create_session_plane_app(app, auth=SharedTokenAuth(TOKEN))
                delivery = HttpTurnDelivery(
                    token=TOKEN, transport=httpx.ASGITransport(app=internal)
                )
            else:
                delivery = InProcessTurnDelivery(app, inputs)
            dropped = await delivery.withdraw_forwards(
                conv.id,
                WORKSPACE + 1 if target == "other-workspace" else WORKSPACE,
                "b" * 32 if target == "other-project" else PROJECT,
                link,
            )
            kept = {claimed: "incomplete", other: "in_progress"}
            if target != "lead":
                kept[waiting] = "in_progress"
            assert dropped == (1 if target == "lead" else 0)
            assert {item.id: item.status for item in store.list_pending_inputs(conv.id)} == kept
            written = store.get_labels(conv.id, (FORWARDED_INPUT_CAP_LABEL,))
            assert set(entries(written[FORWARDED_INPUT_CAP_LABEL])) == set(kept)
            notes = store.list_items(conv.id, type="error").data
            assert len(notes) == (1 if target == "lead" else 0)
        finally:
            if isinstance(delivery, HttpTurnDelivery):
                await delivery.aclose()
            await inputs.shutdown()


@pytest.mark.asyncio
async def test_golden_withdraw_forwards_request_and_reply(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    # Frozen wire examples catch skew that a same-version round trip conceals.
    from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app

    [(wire, reply)] = fixture_pairs("withdraw-")
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        conv = store.create_conversation(project_id=PROJECT, agent_id=uuid.uuid4().hex)
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory", host_sharded=True)
        app.state.session_inputs = inputs
        internal = create_session_plane_app(app, auth=SharedTokenAuth(TOKEN))
        try:
            await _queue_forward(inputs, conv.id, wire["binding_id"])
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=internal), base_url="http://plane"
            ) as raw:
                response = await raw.post(
                    "/internal/v1/turns/withdraw-forwards",
                    json={**wire, "session_id": conv.id, "future_optional": True},
                    headers={"X-Omnigent-Plane-Token": TOKEN, "X-Workspace-Id": "999"},
                )
            assert response.status_code == 200 and response.json() == reply
            assert response.headers["X-Omnigent-Plane-Api"] == PLANE_API_VERSION
            await _queue_forward(inputs, conv.id, wire["binding_id"])
            async with HttpTurnDelivery(
                token=TOKEN, transport=httpx.ASGITransport(app=internal)
            ) as client:
                assert (
                    await client.withdraw_forwards(
                        conv.id, wire["workspace_id"], wire["project_id"], wire["binding_id"]
                    )
                    == reply["dropped"]
                )
        finally:
            await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", ["route-missing", "method-missing", "gone", "unavailable", "unreachable"]
)
async def test_an_older_session_plane_skips_withdrawing_forwards(
    reply: str, caplog: pytest.LogCaptureFixture
) -> None:
    # A session plane released before this request must not fail the link's removal; any
    # other non-answer raises, so its caller logs it.

    def server(request: httpx.Request) -> httpx.Response:
        if reply == "unreachable":
            raise httpx.ConnectError("unreachable", request=request)
        status = {"route-missing": 404, "method-missing": 405, "gone": 404, "unavailable": 503}
        code = {"route-missing": "not_found", "gone": "gone"}.get(reply, "retry")
        return httpx.Response(
            status[reply],
            headers={PLANE_API_HEADER: "1.1" if reply.endswith("missing") else "1.2"},
            json={"code": code, "message": "test"},
        )

    async with HttpTurnDelivery(token=TOKEN, transport=httpx.MockTransport(server)) as client:
        if reply in ("unavailable", "unreachable"):
            with pytest.raises((RuntimeError, httpx.RequestError)):
                await client.withdraw_forwards("d" * 32, WORKSPACE, PROJECT, "e" * 32)
        else:
            assert await client.withdraw_forwards("d" * 32, WORKSPACE, PROJECT, "e" * 32) == 0
    assert ("can't withdraw queued forwards" in caplog.text) is reply.endswith("missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["project", "workspace", "grant-limit"])
async def test_interrupt_receiver_refuses_other_scope(
    runtime_init: None, db_uri: str, tmp_path: Path, scope: str
) -> None:
    with workspace_scope(WORKSPACE):
        permissions = SqlAlchemyPermissionStore(db_uri)
        app = _app(
            db_uri,
            tmp_path,
            "factory",
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permissions,
        )
        inputs = app.state.session_inputs
        target = inputs.conversations.create_conversation(project_id=PROJECT)
        try:
            if scope == "grant-limit":
                permissions.grant("owner@example.test", target.id, LEVEL_OWNER)
                for index in range(100):
                    permissions.grant(f"reader{index}@example.test", target.id, LEVEL_READ)
            saved = await _queue_forward(inputs, target.id, "e" * 32)
            app.state.session_interrupt = AsyncMock()
            body = SessionInterruptRequest(
                workspace_id=WORKSPACE + 1 if scope == "workspace" else WORKSPACE,
                project_id="b" * 32 if scope == "project" else PROJECT,
                session_id=target.id,
            )
            with pytest.raises(OmnigentError) as error:
                await app.state.turn_delivery.interrupt(body)
            assert error.value.code == ErrorCode.FORBIDDEN
            app.state.session_interrupt.assert_not_called()
            assert inputs.conversations.get_item(target.id, saved) is not None
        finally:
            await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["first", "later"])
async def test_a_cancelled_withdrawal_still_reports_each_committed_removal(
    runtime_init: None, db_uri: str, tmp_path: Path, held: str
) -> None:
    # Shutdown can cancel a withdrawal while a removal commits. The note must still count
    # it and its cap must still go, since no later pass can repeat the drop.
    import asyncio
    import sqlite3

    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversationItem
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
    from tests._helpers.polling import poll_until_async

    dialect = sa.make_url(db_uri).get_backend_name()
    if dialect not in ("sqlite", "postgresql"):
        pytest.skip("Lock-wait detection is only reliable on SQLite and PostgreSQL")
    if held == "later" and dialect == "sqlite":
        pytest.skip("SQLite locks the whole database, so only the first removal can be held")
    link = "e" * 32
    with workspace_scope(WORKSPACE):
        store = SqlAlchemyConversationStore(db_uri)
        conv = store.create_conversation(project_id=PROJECT, agent_id=uuid.uuid4().hex)
        inputs = ManagedStartupInputs(store, HostRegistry())
        app = _app(db_uri, tmp_path, "factory", host_sharded=True)
        app.state.session_inputs = inputs
        ids = [
            await _queue_forward(inputs, conv.id, link) for _ in range(2 if held == "later" else 1)
        ]
        # Another connection holds the lock the held removal's write needs.
        if dialect == "sqlite":
            holder = sqlite3.connect(sa.make_url(db_uri).database, isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            release = holder.close
        else:
            engine = sa.create_engine(db_uri)
            connection = engine.connect()
            transaction = connection.begin()
            holder_id = connection.execute(sa.text("SELECT pg_backend_pid()")).scalar()
            connection.execute(
                sa.select(SqlConversationItem.id)
                .where(
                    SqlConversationItem.workspace_id == WORKSPACE,
                    SqlConversationItem.conversation_id == conv.id,
                    SqlConversationItem.id == ids[-1],
                )
                .with_for_update()
            )

            def release() -> None:
                transaction.rollback()
                connection.close()

        def waiting() -> bool:
            if dialect == "sqlite":
                # The pass is inside its joined removal, which the lock now holds back.
                coro = withdrawal.get_coro()
                while coro is not None:
                    if getattr(coro, "cr_code", None) and coro.cr_code.co_name == "await_joined":
                        return True
                    coro = getattr(coro, "cr_await", None)
                return False
            # Only a wait on this test's own holder counts.
            query = (
                "SELECT COUNT(*) FROM pg_stat_activity WHERE :holder = ANY(pg_blocking_pids(pid))"
            )
            with engine.connect() as probe:
                return bool(probe.execute(sa.text(query), {"holder": holder_id}).scalar())

        withdrawal = asyncio.create_task(
            InProcessTurnDelivery(app, inputs).withdraw_forwards(conv.id, WORKSPACE, PROJECT, link)
        )
        try:
            await poll_until_async(waiting, timeout_s=10)
            withdrawal.cancel()
        finally:
            release()
        with pytest.raises(asyncio.CancelledError):
            await withdrawal
        try:
            assert store.list_pending_inputs(conv.id) == []
            notes = [item.data.message for item in store.list_items(conv.id, type="error").data]
            assert notes == [
                "A queued Slack request wasn't sent: its Slack link was removed."
                if held == "first"
                else "2 queued Slack requests weren't sent: their Slack link was removed."
            ]
            assert FORWARDED_INPUT_CAP_LABEL not in store.get_labels(
                conv.id, (FORWARDED_INPUT_CAP_LABEL,)
            )
        finally:
            if dialect != "sqlite":
                engine.dispose()
            await inputs.shutdown()
