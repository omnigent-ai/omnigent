"""Bounded delivery across the plane boundary and unchanged local hooks."""

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.planes.api import CostEvent, SessionEventsRequest, TurnEndedEvent
from omnigent.planes.session_events import SessionEventSender
from omnigent.server.feature_flags import Feature, FeatureFlags
from tests._helpers.statements import recorded_statements
from tests.factory.test_notifications import _Board
from tests.planes._fixtures import assert_fixture_hashes, fixture_pairs
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init


class _Transport:
    """The remote plane boundary, with a switch for a lost request."""

    def __init__(self) -> None:
        self.batches: list[tuple[str, SessionEventsRequest]] = []
        self.received = asyncio.Event()
        self.lost = False
        self.probes: list[str] = []

    def ready(self) -> bool:
        return True

    async def probe(self, project_id: str) -> None:
        self.probes.append(project_id)

    async def send(self, project_id: str, request: SessionEventsRequest) -> None:
        self.batches.append((project_id, request))
        self.received.set()
        if self.lost:
            raise TimeoutError


def _event(index: int) -> TurnEndedEvent:
    return TurnEndedEvent(session_id=str(index), owner_id=None, status="completed", at=1)


@pytest.mark.asyncio
async def test_two_plane_off_grid_and_live_sender(db_uri: str) -> None:
    # Combined dispatch and scheduler budgets catch off-state work outside the sender itself.
    from datetime import date
    from threading import enumerate as threads

    board = _Board(db_uri)
    runtime = board.factory
    project = board.project()
    conversation = board.conversations.get_conversation(board.session(project))
    assert conversation is not None
    transport = _Transport()
    enabled = False
    sender = SessionEventSender(transport, deployment_enabled=lambda: enabled)
    loop = asyncio.get_running_loop()
    try:
        before_tasks = asyncio.all_tasks()
        before_timers = set(vars(loop)["_scheduled"])
        before_threads = set(threads())
        with recorded_statements(db_uri) as statements:
            for path in ("start", "cost", "capture", "stored", "turn", "sender"):
                if path == "start":
                    runtime.start_session_events(transport, enabled=lambda: enabled)
                elif path == "cost":
                    runtime.cost_delta(conversation, None, 0.001)
                elif path == "capture":
                    assert (
                        runtime.capture_turn_end(
                            conversation.id,
                            None,
                            board.conversations,
                            before_position=None,
                            last_item_id=None,
                            capture_current=True,
                        )
                        is None
                    )
                elif path == "stored":
                    runtime.stored_turn_end(conversation, None, "completed", board.conversations)
                elif path == "turn":
                    runtime.turn_end(conversation, None, "completed")
                else:
                    sender.start()
                    assert not sender.remote_ready(project.id)
                    sender.enqueue(project.id, _event(0))
                    await sender.flush()
                assert statements == [], path
                assert asyncio.all_tasks() == before_tasks, path
                assert set(vars(loop)["_scheduled"]) == before_timers, path
                assert set(threads()) == before_threads, path
        assert sender._task is None
        assert runtime._session_event_sender is None
        enabled = True
        runtime.start_session_events(transport, enabled=lambda: enabled)
        live_sender = runtime._session_event_sender
        assert live_sender is not None
        enabled = False
        with recorded_statements(db_uri) as statements:
            runtime.cost_delta(conversation, None, 0.001)
            runtime.turn_end(conversation, None, "completed")
            runtime.stored_turn_end(conversation, None, "completed", board.conversations)
        assert statements == []
        assert not live_sender._queue
        await runtime.stop_session_events()
        enabled = True
        assert sender.remote_ready(project.id)
        sender.enqueue(
            project.id,
            CostEvent(
                session_id=conversation.id,
                owner_id=None,
                root_session_id=conversation.id,
                day=date(2026, 12, 6),
                micro_usd=1000,
            ),
        )
        await sender.flush()
        assert len(transport.batches) == 1
        # Starting from an event schedules the timer only after the gate opens.
        await asyncio.sleep(0)
        assert sender._task is not None
        enabled = False
        with recorded_statements(db_uri) as statements:
            await sender.flush()
        assert statements == []
    finally:
        await sender.stop()
        runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["probe", "send"])
async def test_live_disable_during_project_check_stops_transport(boundary: str) -> None:
    # The project predicate crosses a thread boundary where a live flag can change.
    enabled = True

    def project_enabled(project_id: str) -> bool:
        nonlocal enabled
        enabled = False
        return True

    transport = _Transport()
    sender = SessionEventSender(
        transport, enabled=project_enabled, deployment_enabled=lambda: enabled
    )
    if boundary == "probe":
        assert sender.remote_ready("project")
    else:
        sender.enqueue("project", _event(0))
    await sender.flush()
    assert transport.probes == []
    assert transport.batches == []


@pytest.mark.asyncio
async def test_overflow_preserves_newest_events_and_workspace_groups() -> None:
    # Overflow and mixed tenants interact across flushes, beyond a single enqueue's diff.
    transport = _Transport()
    sender = SessionEventSender(transport, deployment_enabled=True)
    from datetime import date

    for index in range(1051):
        with workspace_scope(index % 2):
            sender.enqueue(
                f"project-{index % 3}",
                CostEvent(
                    session_id=str(index),
                    root_session_id=str(index),
                    owner_id=None,
                    day=date(2026, 12, 6),
                    micro_usd=index + 1,
                ),
            )
    assert sender.dropped == 51
    assert sender.dropped_micro_usd == sum(range(1, 52))
    await sender.flush()
    events = [
        (project, request.workspace_id, event)
        for project, request in transport.batches
        for event in request.events
    ]
    assert sorted(int(event.session_id) for _, _, event in events) == list(range(51, 1051))
    assert all(project == f"project-{int(event.session_id) % 3}" for project, _, event in events)
    assert all(workspace == int(event.session_id) % 2 for _, workspace, event in events)
    assert all(len(request.events) <= 50 for _, request in transport.batches)
    transport.lost = True
    sender.enqueue(
        "project",
        CostEvent(
            session_id="1051",
            root_session_id="1051",
            owner_id=None,
            day=date(2026, 12, 6),
            micro_usd=1052,
        ),
    )
    await sender.flush()
    assert sender.lost == 1
    assert sender.dropped_micro_usd == sum(range(1, 52)) + 1052
    sent = len(transport.batches)
    await sender.flush()
    assert len(transport.batches) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("count,flush_failure", [(1, False), (50, False), (1, True)])
async def test_flushes_at_threshold_or_after_one_second(
    count: int, flush_failure: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real loop catches missed cross-thread wakes and the timer's low-traffic path.
    transport = _Transport()
    if count == 50:
        monkeypatch.setattr("omnigent.planes.session_events.FLUSH_SECONDS", 60.0)
    sender = SessionEventSender(transport, deployment_enabled=True)
    if flush_failure:
        # An unexpected flush error must not kill the only consumer of future events.
        original_flush = sender.flush

        async def fail_once() -> None:
            monkeypatch.setattr(sender, "flush", original_flush)
            raise RuntimeError("injected flush failure")

        monkeypatch.setattr(sender, "flush", fail_once)
        monkeypatch.setattr("omnigent.planes.session_events.FLUSH_SECONDS", 0.01)
    sender.start()
    try:
        for index in range(count):
            await asyncio.to_thread(sender.enqueue, "project", _event(index))
        await asyncio.wait_for(transport.received.wait(), 2)
        assert sum(len(request.events) for _, request in transport.batches) == count
    finally:
        await sender.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True], ids=["all", "session"])
async def test_gate_and_direct_hook_equivalence(db_uri: str, remote: bool) -> None:
    # The real project gate and SQL budget catch flag-off work and changed local timing.
    board = _Board(db_uri)
    transport = _Transport()
    runtime = board.factory
    project = board.project()
    session_id = board.session(project)
    conversation = board.conversations.get_conversation(session_id)
    assert conversation is not None
    direct: list[Any] = []
    runtime.on_turn_end(direct.append, enabled=lambda: True, eligible=lambda: not remote)
    runtime.on_cost_delta(direct.append, enabled=lambda: True)
    if remote:
        runtime._background_enabled = lambda: False
        runtime.start_beta_hooks()
        runtime.start_session_events(transport, enabled=lambda: True)
    try:
        if remote:
            # The sender still captures with usage closed and no eligible local consumer.
            captured = runtime.capture_turn_end(
                session_id,
                None,
                board.conversations,
                before_position=None,
                last_item_id=None,
                capture_current=True,
            )
            assert captured == conversation
            runtime.stored_turn_end(captured, None, "completed", board.conversations)
        else:
            runtime.turn_end(conversation, None, "completed")
        runtime.cost_delta(conversation, None, 0.00152)
        if remote:
            sender = runtime._session_event_sender
            assert sender is not None
            await sender.flush()
            events = transport.batches[0][1].events
            assert isinstance(events[0], TurnEndedEvent)
            assert isinstance(events[1], CostEvent)
            assert events[0].boundary == conversation.next_position
            assert events[1].micro_usd == 1520
            assert direct == []
        else:
            assert [event.conversation for event in direct] == [conversation, conversation]
            assert runtime._session_event_sender is None
        if remote:
            from datetime import date

            # A flag can close while accepted events are waiting for their flush.
            runtime.turn_end(conversation, None, "completed")
            for index in range(50):
                sender.enqueue(
                    project.id,
                    CostEvent(
                        session_id=str(index),
                        root_session_id=str(index),
                        owner_id=None,
                        day=date(2026, 12, 6),
                        micro_usd=index + 1,
                    ),
                )
        board.flag_off.add("owner@example.com")
        runtime._may_be_enabled = lambda: False
        before = len(transport.batches), len(direct)
        with recorded_statements(db_uri) as statements:
            runtime.turn_end(conversation, None, "completed")
            runtime.cost_delta(conversation, None, 0.1)
            if remote:
                await sender.flush()
        assert not statements
        assert before == (len(transport.batches), len(direct))
        if remote:
            assert sender.dropped == 51
            assert sender.dropped_micro_usd == sum(range(1, 51))
    finally:
        await runtime.stop_session_events()
        runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer",
    [
        "old-404",
        "old-405",
        "unadvertised",
        "timeout",
        "probe-503",
        "new",
        "upgrade",
        "gone-404",
        "gone-405",
        "minor-0",
    ],
)
async def test_gate_and_direct_hook_equivalence_during_version_skew(
    db_uri: str, peer: str
) -> None:
    # Real beta costs expose systematic loss while a receiver upgrades behind a cached probe.
    from dataclasses import replace

    from omnigent.factory.beta import cost, usage
    from omnigent.planes.api import PLANE_API_HEADER
    from omnigent.planes.http_client import HttpSessionEvents

    board = _Board(db_uri)
    runtime = board.factory
    project = board.project()
    session = board.conversations.get_conversation(board.session(project))
    assert session is not None
    session = replace(session, next_position=0)
    now = [1000.0]
    version = ["1.1" if peer in ("new", "gone-404", "gone-405", "minor-0", "probe-503") else "1.0"]
    probes: list[httpx.Request] = []
    batches: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        headers = {} if peer == "unadvertised" else {PLANE_API_HEADER: version[0]}
        if request.method == "OPTIONS":
            probes.append(request)
            if peer == "timeout":
                raise httpx.ReadTimeout("probe timed out", request=request)
            if peer == "probe-503":
                return httpx.Response(503, headers=headers)
            return httpx.Response(404 if peer == "old-404" else 405, headers=headers)
        batches.append(request)
        if peer in ("gone-404", "gone-405", "minor-0"):
            return httpx.Response(
                {"gone-404": 404, "gone-405": 405, "minor-0": 503}[peer],
                headers={PLANE_API_HEADER: "1.0" if peer == "minor-0" else "1.1"},
            )
        return httpx.Response(200 if version[0] == "1.1" else 404, headers=headers, json={})

    runtime.start_beta_hooks()
    async with HttpSessionEvents(
        deployment_enabled=True,
        token="plane-token",
        transport=httpx.MockTransport(server),
        clock=lambda: now[0],
    ) as receiver:
        runtime.start_session_events(receiver, enabled=lambda: True)
        sender = runtime._session_event_sender
        assert sender is not None
        try:
            runtime.turn_end(session, None, "completed")
            runtime.cost_delta(session, None, 0.001)
            assert runtime._stores["cost_buffer"].flush() == 1
            assert usage.telemetry(runtime.beta, project.id)["counts"] == {"turn.ended": 1}
            await sender.flush()
            assert len(probes) == 1 and not batches
            runtime.turn_end(session, None, "completed")
            runtime.cost_delta(session, None, 0.001)
            await sender.flush()
            assert len(batches) == (1 if peer in ("new", "gone-404", "gone-405", "minor-0") else 0)
            assert len(probes) == 1
            runtime._stores["cost_buffer"].flush()
            assert cost.spend(runtime.beta, project.id)["total_micros"] == (
                1000 if peer == "new" else 2000
            )
            if peer in ("gone-404", "gone-405", "minor-0"):
                runtime.cost_delta(session, None, 0.001)
                await sender.flush()
                assert len(batches) == 1 and len(probes) == 1
                runtime._stores["cost_buffer"].flush()
                assert cost.spend(runtime.beta, project.id)["total_micros"] == 3000
            if peer == "upgrade":
                version[0] = "1.1"
                now[0] += 299
                runtime.cost_delta(session, None, 0.001)
                await sender.flush()
                assert len(probes) == 1 and not batches
                now[0] += 2
                runtime.cost_delta(session, None, 0.001)
                await sender.flush()
                assert len(probes) == 2
                runtime.cost_delta(session, None, 0.001)
                await sender.flush()
                assert len(batches) == 1
            assert sender.lost == sender.dropped == 0
        finally:
            await runtime.stop_session_events()
            runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["local", "inprocess", "http"])
@pytest.mark.parametrize("kind", ["turn", "cost"])
@pytest.mark.parametrize("rotated", [False, True])
async def test_captured_account_generation_survives_delivery(
    db_uri: str, form: str, kind: str, rotated: bool
) -> None:
    # Real account-fenced writes expose authority lost when a queued event crosses processes.
    from sqlalchemy.orm import Session

    from omnigent.db.account_authority import account_authority_scope, account_checks_scope
    from omnigent.db.db_models import SqlUser
    from omnigent.db.utils import get_or_create_engine
    from omnigent.planes.handlers import SharedTokenAuth, create_project_plane_app
    from omnigent.planes.http_client import HttpSessionEvents
    from omnigent.planes.inprocess import InProcessSessionEvents

    board = _Board(db_uri)
    runtime = board.factory
    project = board.project()
    conversation = board.conversations.get_conversation(board.session(project))
    assert conversation is not None
    owner = project.user_id
    assert owner is not None
    engine = get_or_create_engine(db_uri)
    with Session(engine) as sql:
        sql.add(SqlUser(id=owner, account_generation="a" * 32))
        sql.commit()

    # Both existing callbacks may perform account-fenced beta writes.
    def write_scope(event: Any) -> None:
        runtime.beta.ensure_user_scope(event.owner_id)

    runtime.on_turn_end(write_scope, enabled=lambda: True)
    runtime.on_cost_delta(write_scope, enabled=lambda: True)
    transport = _Transport()
    if form != "local":
        runtime.start_session_events(transport, enabled=lambda: True)

    def emit() -> None:
        if kind == "turn":
            runtime.turn_end(conversation, owner, "completed")
        else:
            runtime.cost_delta(conversation, owner, 0.001)

    receiver = None
    try:
        with account_authority_scope(owner, "a" * 32):
            if form != "local":
                emit()
        if rotated:
            with Session(engine) as sql:
                user = sql.get(SqlUser, (0, owner))
                assert user is not None
                user.account_generation = "b" * 32
                sql.commit()
        if form == "local":
            with account_checks_scope(False), account_authority_scope(owner, "a" * 32):
                emit()
        else:
            sender = runtime._session_event_sender
            assert sender is not None
            await sender.flush()
            receiver = InProcessSessionEvents(runtime)
            if form == "http":
                app = SimpleNamespace(
                    state=SimpleNamespace(
                        factory=runtime,
                        feature_flags=FeatureFlags(
                            frozenset({Feature.FACTORY, Feature.TWO_PLANE})
                        ),
                    )
                )
                receiver = HttpSessionEvents(
                    deployment_enabled=True,
                    token="plane-token",
                    transport=httpx.ASGITransport(
                        app=create_project_plane_app(app, auth=SharedTokenAuth("plane-token"))
                    ),
                )
            # Delivery happens outside the authority that captured the event.
            for target, request in transport.batches:
                with account_checks_scope(False):
                    await receiver.send(target, request)
        assert (runtime.beta.get_user_scope(owner) is not None) is (not rotated)
    finally:
        if form == "http" and receiver is not None:
            await receiver.aclose()
        await runtime.stop_session_events()
        runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["inprocess", "http"])
async def test_receiver_preserves_turn_deduplication_and_cost_day(
    db_uri: str,
    form: str,
) -> None:
    # Real beta stores catch midnight drift, replayed turns and lost integer precision.
    import time
    from datetime import UTC, datetime

    from omnigent.factory.beta import cost, usage
    from omnigent.planes.inprocess import InProcessSessionEvents

    board = _Board(db_uri)
    runtime = board.factory
    with workspace_scope(41):
        project = board.project()
        session_id = board.session(project)
    yesterday = int(time.time()) - 86400
    micros = 2**54 + 1
    request = SessionEventsRequest(
        workspace_id=41,
        events=[
            TurnEndedEvent(
                session_id=session_id,
                owner_id=None,
                status="completed",
                at=int(time.time()),
                boundary=0,
                session_created_at=yesterday,
            ),
            CostEvent(
                session_id=session_id,
                root_session_id=session_id,
                owner_id=None,
                day=datetime.fromtimestamp(yesterday, UTC).date(),
                micro_usd=micros,
            ),
        ],
    )
    runtime.start_beta_hooks()
    try:
        receiver = InProcessSessionEvents(runtime)
        if form == "http":
            from omnigent.planes.handlers import SharedTokenAuth, create_project_plane_app
            from omnigent.planes.http_client import HttpSessionEvents

            app = SimpleNamespace(
                state=SimpleNamespace(
                    factory=runtime,
                    feature_flags=FeatureFlags(frozenset({Feature.FACTORY, Feature.TWO_PLANE})),
                )
            )
            internal = create_project_plane_app(app, auth=SharedTokenAuth("plane-token"))
            receiver = HttpSessionEvents(
                deployment_enabled=True,
                token="plane-token",
                transport=httpx.ASGITransport(app=internal),
            )
        await receiver.send(project.id, request)
        await receiver.send(project.id, request)
        buffer = runtime._stores["cost_buffer"]
        assert buffer.flush() == 1
        with workspace_scope(41):
            spend = cost.spend(runtime.beta, project.id, now=yesterday)
            assert spend["total_micros"] == 2 * micros
            counts = usage.telemetry(runtime.beta, project.id, now=yesterday)
            assert counts["counts"] == {"turn.ended": 1}

            # A second writer can opt out after the sender check has warmed this cache.
            from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore

            assert runtime.session_events_open(project.id)
            SqlAlchemyFactorySettingsStore(db_uri).update(
                project.id, actor_user_id=project.user_id, changes={"enabled": False}
            )
        if form == "http":
            with pytest.raises(RuntimeError):
                await receiver.send(project.id, request)
        else:
            await receiver.send(project.id, request)
        assert buffer.flush() == 0

    finally:
        if form == "http":
            await receiver.aclose()
        runtime.close()


@pytest.mark.asyncio
async def test_private_event_auth_gate_and_validation_grid(
    runtime_init: None, db_uri: str, tmp_path
) -> None:
    # Real owner/project flags catch ambient-user rejection without weakening query-free shutdown.
    from omnigent.planes.handlers import SharedTokenAuth, create_project_plane_app
    from tests.server.test_factory_lifecycle import _app

    board = _Board(db_uri)
    with workspace_scope(41):
        project = board.project()

    class WorkspaceFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return feature is Feature.TWO_PLANE or (
                feature is Feature.FACTORY and current_workspace_id() == 41
            )

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return self.enabled(feature)

    class OwnerFlags(WorkspaceFlags):
        def enabled(self, feature: Feature) -> bool:
            return feature is Feature.TWO_PLANE

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return (
                feature is Feature.FACTORY
                and current_workspace_id() == 41
                and user_id == project.user_id
            )

    flags = WorkspaceFlags(frozenset({Feature.FACTORY, Feature.TWO_PLANE}))
    app = _app(db_uri, tmp_path, "factory,two_plane")
    internal = create_project_plane_app(app, auth=SharedTokenAuth("plane-token"))
    path = f"/internal/v1/projects/{project.id}/session-events"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=internal), base_url="http://plane"
        ) as client:
            for token, values, events, expected in [
                (None, flags, [], 401),
                ("wrong", flags, [], 401),
                ("plane-token", FeatureFlags(), [], 503),
                ("plane-token", FeatureFlags(frozenset({Feature.FACTORY})), [], 503),
                ("plane-token", flags, [{}], 422),
                ("plane-token", flags, [_event(0).model_dump()] * 51, 422),
                ("plane-token", flags, [], 200),
                ("plane-token", OwnerFlags(), [], 200),
            ]:
                app.state.feature_flags = values
                with recorded_statements(db_uri) as statements:
                    response = await client.post(
                        path,
                        json={"workspace_id": 41, "events": events},
                        headers={} if token is None else {"X-Omnigent-Plane-Token": token},
                    )
                assert response.status_code == expected
                assert response.headers["X-Omnigent-Plane-Api"] == "1.2"
                if expected != 200:
                    assert not statements
            response = await client.post(
                path,
                json={"workspace_id": 42, "events": []},
                headers={"X-Omnigent-Plane-Token": "plane-token"},
            )
            assert response.status_code == 503
            with workspace_scope(41):
                app.state.factory.settings.update(
                    project.id, actor_user_id=project.user_id, changes={"enabled": False}
                )
            response = await client.post(
                path,
                json={"workspace_id": 41, "events": []},
                headers={"X-Omnigent-Plane-Token": "plane-token"},
            )
            assert response.status_code == 503
    finally:
        app.state.factory.close()
        board.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", 404, 503, 401, 403, 409, 422, 200])
async def test_http_batches_are_not_retried(failure: str | int) -> None:
    # Ambiguous acknowledgements must not replay additive cost deltas.
    from omnigent.planes.http_client import HttpSessionEvents

    attempts: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.method == "OPTIONS":
            return httpx.Response(405, headers={"X-Omnigent-Plane-Api": "1.1"})
        attempts.append(request)
        assert request.extensions["timeout"]["read"] == 2.0
        assert request.headers["X-Databricks-Omnigent-Slice-Key"] == "project"
        if failure == "timeout":
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(int(failure), json={})

    async with HttpSessionEvents(
        deployment_enabled=True, token="plane-token", transport=httpx.MockTransport(server)
    ) as client:
        request = SessionEventsRequest(workspace_id=0, events=[_event(0)])
        if failure == 200:
            await client.send("project", request)
        else:
            with pytest.raises((RuntimeError, httpx.TimeoutException)):
                await client.send("project", request)
        assert len(attempts) == 1
        if failure in (401, 403):
            with pytest.raises(RuntimeError):
                await client.send("project", request)
            assert len(attempts) == 1


@pytest.mark.asyncio
async def test_event_fixture_replays_through_client_and_handler(db_uri: str) -> None:
    # Frozen wire bytes cover optional boundaries and unknown fields across releases.
    from omnigent.planes.handlers import SharedTokenAuth, create_project_plane_app
    from omnigent.planes.http_client import HttpSessionEvents

    board = _Board(db_uri)
    with workspace_scope(41):
        project = board.project()
    app = SimpleNamespace(
        state=SimpleNamespace(
            factory=board.factory,
            feature_flags=FeatureFlags(frozenset({Feature.FACTORY, Feature.TWO_PLANE})),
        )
    )
    internal = create_project_plane_app(app, auth=SharedTokenAuth("plane-token"))
    try:
        for wire, reply in fixture_pairs("session-events"):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=internal), base_url="http://plane"
            ) as raw:
                response = await raw.post(
                    f"/internal/v1/projects/{project.id}/session-events",
                    json={**wire, "future_optional": True},
                    headers={"X-Omnigent-Plane-Token": "plane-token", "X-Workspace-Id": "999"},
                )
                assert response.status_code == 200 and response.json() == reply
            async with HttpSessionEvents(
                deployment_enabled=True,
                token="plane-token",
                transport=httpx.ASGITransport(app=internal),
            ) as client:
                await client.send(project.id, SessionEventsRequest.model_validate(wire))
    finally:
        board.factory.close()


def test_event_fixtures_are_immutable() -> None:
    # Wire changes need a new version rather than silently changing old examples.
    assert_fixture_hashes(
        "session-events",
        {
            "session-events.request.json": (
                "0bd5b012d622ab2c35db8b650696be3fbdfd2bd781d542dce6aa8ac9e3215976"
            ),
            "session-events.reply.json": (
                "ca3d163bab055381827226140568f3bef7eaac187cebd76878e0b63e9e442356"
            ),
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["all", "session"])
@pytest.mark.parametrize("features", ["", "factory"])
async def test_only_enabled_session_plane_starts_injected_sender(
    runtime_init: None, db_uri: str, tmp_path, plane: str, features: str
) -> None:
    # Real startup catches accidental batching in all mode or new flag-off background work.
    from tests.server.test_factory_lifecycle import _app

    transport = _Transport()
    app = _app(db_uri, tmp_path, features + ",two_plane", plane=plane, session_events=transport)
    for _cycle in range(2):
        before = len(transport.batches)
        async with app.router.lifespan_context(app):
            assert (app.state.factory._session_event_sender is not None) is (
                plane == "session" and features == "factory"
            )
            if plane == "session" and features == "factory":
                board = _Board(db_uri)
                try:
                    project = board.project(owner=None)
                    conversation = board.conversations.get_conversation(board.session(project))
                    assert conversation is not None
                    runtime = app.state.factory
                    runtime.turn_end(conversation, None, "completed")
                    runtime.cost_delta(conversation, None, 0.001)
                    await runtime._session_event_sender.flush()
                    assert [
                        event.kind
                        for _, batch in transport.batches[before:]
                        for event in batch.events
                    ] == ["turn_ended", "cost"]
                finally:
                    board.factory.close()
