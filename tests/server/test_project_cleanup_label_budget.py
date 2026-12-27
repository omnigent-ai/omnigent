"""Cleanup reads only labels needed to route and tear down its sessions."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.test_factory_access import AGENT_ID, ALICE, AS_ALICE, _app, _client, _seed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workspace_case", ["bounded", "oversized", "multibyte", "old_certificate"]
)
async def test_cleanup_label_reads_remain_projected(
    runtime_init: None, db_uri: str, tmp_path: Path, workspace_case: str
) -> None:
    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    try:
        if workspace_case == "oversized" and engine.dialect.name != "sqlite":
            pytest.skip("This backend enforces the stored workspace character limit")
        async with _client(app) as client:
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            from omnigent.db.db_models import SqlConversationMetadata

            if workspace_case != "bounded":
                from omnigent.entities import MessageData, NewConversationItem

                assert store.set_conversation_project(root, None)
                workspace_limit = SqlConversationMetadata.__table__.c.workspace.type.length
                workspace = (
                    "x" * (workspace_limit + 1)
                    if workspace_case == "oversized"
                    else "🌍" * workspace_limit
                )
                created = await client.post(
                    "/v1/sessions",
                    headers=AS_ALICE,
                    json={"agent_id": AGENT_ID, "project_id": project, "workspace": workspace},
                )
                assert created.status_code == 201, created.text
                root = created.json()["id"]
                history = store.append(
                    root,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="saved-response",
                            data=MessageData(
                                role="user",
                                content=[{"type": "input_text", "text": "Keep this history"}],
                            ),
                        )
                    ],
                )
            else:
                with store._engine.begin() as db:
                    db.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id == root)
                        .values(workspace="/tmp/" + "directory/" * 40)
                    )
            if workspace_case in {"multibyte", "old_certificate"}:
                from omnigent.server.project_cleanup_walks import CLEANUP_WALK_MEMBER_CAP

                member_ids = [root] + [
                    store.create_conversation(
                        agent_id=AGENT_ID,
                        project_id=project,
                        parent_conversation_id=root,
                        workspace=workspace,
                    ).id
                    for _ in range(CLEANUP_WALK_MEMBER_CAP - 1)
                ]
            else:
                sibling = store.create_conversation(agent_id=AGENT_ID, project_id=project)
                store.add_new_sibling(root, sibling.id, user_id=ALICE, move_existing=True)
                member_ids = [root, sibling.id]
            unrelated = {f"user.label.{n}": "value" for n in range(256)}
            for session_id in member_ids:
                store.set_labels(session_id, unrelated)
            if workspace_case == "old_certificate":
                import hashlib
                import json

                from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
                from omnigent.server.project_session_cleanup import _MEMBER_TEARDOWN_LABEL

                for session_id in member_ids:
                    store.update_conversation(session_id, archived=True)
                members = [store.get_conversation(session_id) for session_id in member_ids]
                old_bindings = [
                    [
                        member.id,
                        member.parent_conversation_id,
                        member.side_chat_parent_id,
                        member.project_id,
                        member.host_id,
                        member.runner_id,
                        member.workspace,
                        member.git_branch,
                        member.archived,
                        member.next_position,
                    ]
                    for member in sorted(members, key=lambda member: member.id)
                ]
                old_certificate = hashlib.sha256(json.dumps(old_bindings).encode()).hexdigest()
                old_key = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.completed.v1"
                for member in members:
                    old_member = hashlib.sha256(
                        json.dumps(
                            [
                                member.project_id,
                                member.host_id,
                                member.workspace,
                                member.git_branch,
                            ]
                        ).encode()
                    ).hexdigest()
                    store.set_labels(
                        member.id,
                        {
                            old_key: old_certificate,
                            _MEMBER_TEARDOWN_LABEL: old_member,
                        },
                    )
            if workspace_case == "oversized":
                archived = await client.patch(
                    f"/v1/sessions/{root}", headers=AS_ALICE, json={"archived": True}
                )
                assert archived.status_code == 200, archived.text
            reads: list[str] = []

            def record(_conn, _cursor, statement, _params, _ctx, _many):
                sql = " ".join(statement.lower().split())
                if sql.startswith("select") and "conversation_labels" in sql:
                    reads.append(sql)

            sa.event.listen(engine, "before_cursor_execute", record)
            import json

            json_dumps = json.dumps

            def small_json(value, *args, **kwargs):
                def contains_workspace(value):
                    return workspace_case in {"multibyte", "old_certificate"} and (
                        value == workspace
                        if isinstance(value, str)
                        else isinstance(value, (list, tuple))
                        and any(map(contains_workspace, value))
                    )

                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    assert not contains_workspace(value), "Binding workspace JSON encoded on loop"
                return json_dumps(value, *args, **kwargs)

            try:
                with (
                    patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0),
                    patch("json.dumps", small_json),
                ):
                    response = await client.post(
                        f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                    )
                    await asyncio.gather(*list(orchestration._detached_stop_tasks))
            finally:
                sa.event.remove(engine, "before_cursor_execute", record)
            if workspace_case == "oversized":
                assert response.status_code == 409, response.text
                error = response.json()["error"]
                assert error["cleanup_code"] == "cleanup_collection_too_large"
                assert error["retryable"] is False
                kept = store.get_conversation(root)
                assert kept is not None and kept.archived and kept.project_id == project
                assert kept.workspace == workspace and kept.labels.items() >= unrelated.items()
                assert store.list_items(root).data == history
                assert store.get_conversation(member_ids[1]).project_id == project
                return
            assert response.status_code == 200, response.text
            assert response.json()["remaining"] is False
            assert reads
            unbounded = [sql for sql in reads if ".key in (" not in sql.replace('"', "")]
            assert not unbounded
            for session_id in member_ids:
                kept = store.get_conversation(session_id)
                assert kept is not None and kept.archived and kept.project_id is None
                assert kept.labels.items() >= unrelated.items()
                if workspace_case in {"multibyte", "old_certificate"}:
                    assert kept.workspace == workspace
                from omnigent.server.project_session_cleanup import _MEMBER_TEARDOWN_LABEL

                assert len(kept.labels[_MEMBER_TEARDOWN_LABEL]) == 64
            if workspace_case in {"multibyte", "old_certificate"}:
                assert store.list_items(root).data == history
            if workspace_case == "old_certificate":
                from omnigent.server.project_session_cleanup import _COMPLETION_CERTIFICATE_LABEL

                kept = store.get_conversation(root)
                assert kept.labels[old_key] == old_certificate
                assert kept.labels[_COMPLETION_CERTIFICATE_LABEL] != old_certificate
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", [False, True])
async def test_cleanup_does_not_archive_a_session_moved_before_write(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: bool
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.db import current_query_name, current_workspace_id
    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.stores.host_store import HostStore

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "local", ALICE)
    app.state.host_store = hosts
    connection = SimpleNamespace(
        hello=SimpleNamespace(version="test"), pending_stops={}, pending_runner_status={}
    )
    frames = []

    def send(conn, text):
        frame = json.loads(text)
        frames.append(frame)
        if frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            conn.pending_stops[frame["request_id"]].set_result({"status": "stopped"})

    monkeypatch.setattr(app.state.host_registry, "get", lambda _: connection)
    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    engine = get_or_create_engine(db_uri)
    probe = sa.create_engine(db_uri)
    try:
        async with _client(app) as client:
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            sibling = None
            if family:
                sibling = store.create_conversation(agent_id=AGENT_ID, project_id=project)
                store.add_new_sibling(root, sibling.id, user_id=ALICE, move_existing=True)
            store.set_host_id(root, host_id, workspace="/tmp/demo")
            store.set_runner_id(root, runner_id)
            member_ids = [root, *([sibling.id] if sibling else [])]
            moved_before_write = False
            move_lock = threading.Lock()

            def move_before_archive(_conn, _cursor, statement, _params, _ctx, _many):
                nonlocal moved_before_write
                if statement.upper() != "BEGIN IMMEDIATE" or not (
                    current_query_name() or ""
                ).endswith("archive_project_member"):
                    return
                with move_lock:
                    if moved_before_write:
                        return
                    with probe.begin() as connection:
                        connection.execute(
                            sa.update(SqlConversationMetadata)
                            .where(
                                SqlConversationMetadata.workspace_id == current_workspace_id(),
                                SqlConversationMetadata.id.in_(member_ids),
                            )
                            .values(project_id="f" * 32)
                        )
                    moved_before_write = True

            sa.event.listen(engine, "before_cursor_execute", move_before_archive)
            try:
                response = await client.post(
                    f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                )
                await asyncio.gather(*list(orchestration._detached_stop_tasks))
            finally:
                sa.event.remove(engine, "before_cursor_execute", move_before_archive)
            assert moved_before_write
            assert response.status_code == 409, response.text
            for session_id in member_ids:
                moved = store.get_conversation(session_id)
                assert moved is not None and moved.project_id == "f" * 32 and not moved.archived
            assert not frames
    finally:
        probe.dispose()
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("race", "sibling_child_count"),
    [
        pytest.param(race, 4, id=race)
        for race in (
            "spawn",
            "rebind",
            "fork_member_receipt",
            "pause",
            "overflow",
            "overflow_evidence",
            "reserve",
            "combined",
            "two_members",
            "sibling_children",
        )
    ]
    + [
        pytest.param("sibling_children", 16, id="sibling_children_cap"),
        pytest.param("sibling_children_changed", 4, id="changed_descendants"),
        pytest.param("certificate_forgery", 4, id="certificate_forgery"),
        pytest.param("oversized_nest", 4, id="oversized_nest"),
        pytest.param("unregistered_child", 4, id="unregistered_child"),
        pytest.param("runnerless_child", 4, id="runnerless_child"),
        pytest.param("runnerless_child_owner_stopped", 4, id="runnerless_child_owner_stopped"),
        pytest.param("hostless_runner", 4, id="hostless_runner"),
    ],
)
async def test_cleanup_rechecks_descendants_after_archive_write(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
    sibling_child_count: int,
) -> None:
    from contextlib import ExitStack

    import httpx
    from starlette.requests import Request

    from omnigent.db import current_query_name
    from omnigent.host.frames import HostHelloFrame
    from omnigent.runtime import get_runner_client, set_runner_client
    from omnigent.server.project_cleanup_walks import (
        CLEANUP_WALK_MEMBER_CAP,
        CleanupBudget,
        CleanupPending,
        CleanupTeardownAllowance,
        cleanup_walk_scope,
        current_cleanup_budget,
    )
    from omnigent.server.routes._sessions import common

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    root = ""
    roots: list[str] = []
    children: list[str] = []
    stopped: list[str] = []
    injected = False
    failed_child = False
    sibling_case = race.startswith("sibling_children")
    from omnigent.server.project_session_cleanup import (
        _COMPLETION_CERTIFICATE_LABEL,
        apply_project_family_cleanup,
        archive_project_member,
    )
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    def handle_stop(request: httpx.Request) -> httpx.Response:
        nonlocal failed_child
        if race == "hostless_runner" and request.method == "GET":
            assert request.url.path == f"/v1/sessions/{root}"
            return httpx.Response(200, json={"status": "idle"})
        if request.method == "POST":
            assert request.url.path.endswith("/events")
            target = request.url.path.split("/")[3]
            if race == "pause" and target in children and not failed_child:
                failed_child = True
                return httpx.Response(503)
            if (
                sibling_case
                and (sibling_child_count == 16 or race.endswith("changed"))
                and (target == children[sibling_child_count] and not failed_child)
            ):
                failed_child = True
                return httpx.Response(503)
            stopped.append(target)
        else:
            assert request.method == "DELETE"
            assert request.url.path in {f"/v1/sessions/{member_id}" for member_id in roots}
        return httpx.Response(200)

    def race_archive(_conn, _cursor, statement, _params, _ctx, _many):
        nonlocal injected
        budget = current_cleanup_budget()
        if injected or budget is None:
            return
        operation = current_query_name() or ""
        if statement.upper() != "BEGIN IMMEDIATE" or not operation.endswith(
            "archive_project_member"
        ):
            return
        injected = True
        added = {
            "overflow": CLEANUP_WALK_MEMBER_CAP + 1,
            "overflow_evidence": CLEANUP_WALK_MEMBER_CAP,
        }
        for _ in range(added.get(race, 1)):
            child = store.create_conversation(agent_id=AGENT_ID, parent_conversation_id=root)
            assert child.project_id is None
            children.append(child.id)
            common._session_status_cache[child.id] = "running"
        if race.startswith("overflow"):
            common._session_status_cache[root] = "running"

    processes = ExitStack()
    replies: list[asyncio.Task[None]] = []
    previous_client = get_runner_client()
    try:
        async with (
            _client(app) as client,
            httpx.AsyncClient(
                transport=httpx.MockTransport(handle_stop), base_url="https://runner.example.com"
            ) as runner_client,
        ):
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            runnerless_case = race.startswith("runnerless_child")
            no_client_case = race == "unregistered_child" or runnerless_case
            set_runner_client(None if no_client_case else runner_client)
            roots.append(root)
            if race == "fork_member_receipt":
                from omnigent.server.auth import LEVEL_OWNER
                from omnigent.server.project_session_cleanup import (
                    _MEMBER_TEARDOWN_LABEL,
                    _member_teardown_value,
                )
                from omnigent.stores.conversation_store import (
                    PROJECT_CLEANUP_LAUNCH_WITHDRAWN,
                    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
                )
                from omnigent.stores.permission_store.sqlalchemy_store import (
                    SqlAlchemyPermissionStore,
                )

                set_runner_client(None)
                store.set_conversation_project(root, None)
                source = store.create_conversation(
                    agent_id=AGENT_ID,
                    project_id=project,
                    workspace="/tmp/example",
                    git_branch="feature/example",
                )
                # The source's cleanup proofs and launch withdrawal are not the continuation's.
                withdrawal = {ROLE_LAUNCH_WITHDRAWN_LABEL_KEY: PROJECT_CLEANUP_LAUNCH_WITHDRAWN}
                cleanup_labels = {
                    _MEMBER_TEARDOWN_LABEL: _member_teardown_value(source),
                    _COMPLETION_CERTIFICATE_LABEL: "1",
                    **withdrawal,
                }
                store.set_labels(source.id, cleanup_labels)
                for fenced in (False, True):
                    store.set_conversation_project(source.id, project)
                    # The continuation route re-adds the source's sandbox labels.
                    fork = store.fork_conversation(
                        source.id,
                        project_id=project if fenced else None,
                        continue_source=True,
                        fence_project=fenced,
                        extra_labels=withdrawal,
                    )
                    assert not cleanup_labels.keys() & fork.labels.keys()
                    SqlAlchemyPermissionStore(db_uri).grant(ALICE, fork.id, LEVEL_OWNER)
                    store.set_conversation_project(source.id, None)
                    with patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
                        placed = await client.patch(
                            f"/v1/sessions/{fork.id}",
                            headers=AS_ALICE,
                            json={"project_id": project, "archived": True},
                        )
                        await asyncio.gather(*list(orchestration._detached_stop_tasks))
                    assert placed.status_code == 200, placed.text
                    current = store.get_conversation(fork.id)
                    assert current.runner_id is None and current.host_id == source.host_id
                    assert current.workspace == source.workspace
                    assert current.git_branch == source.git_branch
                    response = await client.post(
                        f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                    )
                    assert response.status_code == 200 and not response.json()["remaining"], (
                        response.text
                    )
                    completed = store.get_conversation(fork.id)
                    assert completed.project_id is None
                    assert _COMPLETION_CERTIFICATE_LABEL in completed.labels
                    assert _MEMBER_TEARDOWN_LABEL in store.get_conversation(source.id).labels
                return
            if race == "rebind":
                from unittest.mock import AsyncMock

                from omnigent.runner.transports.ws_tunnel.frames import HelloFrame

                set_runner_client(None)
                generations = ("b" * 32, "c" * 32)
                child = store.create_conversation(
                    agent_id=AGENT_ID, parent_conversation_id=root, runner_id=generations[0]
                )
                store.set_host_id(child.id, "a" * 32, workspace="/tmp/demo")
                children.append(child.id)
                observed = []

                def acknowledge(request: httpx.Request) -> httpx.Response:
                    assert request.url.path == f"/v1/sessions/{child.id}/events"
                    generation = request.headers["X-Runner-Generation"]
                    observed.append(generation)
                    if generation == generations[0]:
                        store.clear_runner_id(child.id)
                        assert store.set_runner_id(child.id, generations[1])
                    return httpx.Response(200)

                async with (
                    httpx.AsyncClient(
                        transport=httpx.MockTransport(acknowledge),
                        base_url="https://runner.example.com",
                        headers={"X-Runner-Generation": generations[0]},
                    ) as first_runner,
                    httpx.AsyncClient(
                        transport=httpx.MockTransport(acknowledge),
                        base_url="https://runner.example.com",
                        headers={"X-Runner-Generation": generations[1]},
                    ) as replacement_runner,
                ):
                    for generation, control in zip(
                        generations, (first_runner, replacement_runner), strict=True
                    ):
                        app.state.runner_router._clients[generation] = control
                        app.state.tunnel_registry.register(
                            generation,
                            AsyncMock(),
                            HelloFrame(
                                runner_version="test",
                                frame_protocol_version=1,
                                harnesses=["claude-sdk"],
                                envs=["os_sandbox"],
                                capabilities=[],
                            ),
                        )
                    try:
                        url = f"/v1/projects/{project}/sessions:cleanup"
                        refused = await client.post(url, headers=AS_ALICE)
                        assert refused.status_code == 409, refused.text
                        assert store.get_conversation(root).project_id == project
                        assert store.get_conversation(child.id).runner_id == generations[1]
                        assert observed == [generations[0]]
                        retried = await client.post(url, headers=AS_ALICE)
                        assert retried.status_code == 200 and not retried.json()["remaining"], (
                            retried.text
                        )
                        assert observed == list(generations)
                        assert store.get_conversation(root).project_id is None
                    finally:
                        for generation in generations:
                            app.state.runner_router._clients.pop(generation, None)
                            app.state.tunnel_registry.deregister(generation, retire=False)
                return
            if race == "hostless_runner":
                store.set_runner_id(root, "a" * 32)
                response = await client.post(
                    f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                )
                assert response.status_code == 409, response.text
                error = response.json()["error"]
                assert error["cleanup_code"] == "standalone_runner_exit_unavailable"
                assert error["session_id"] == root and error["runner_id"] == "a" * 32
                assert error["retryable"] is False
                assert "archive and unfile it in one update" in error["message"]
                current = store.get_conversation(root)
                assert not current.archived and current.project_id == project
                recovered = await client.patch(
                    f"/v1/sessions/{root}",
                    headers=AS_ALICE,
                    json={"archived": True, "project_id": ""},
                )
                assert recovered.status_code == 200, recovered.text
                finished = await client.post(
                    f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                )
                assert finished.status_code == 200 and not finished.json()["remaining"]
                deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
                assert deleted.status_code == 200, deleted.text
                return
            if no_client_case:
                import json
                from types import SimpleNamespace

                from omnigent.host.frames import CAP_SESSION_STOP_STATUS
                from omnigent.server.project_session_cleanup import (
                    _STOP_RECEIPT_LABEL,
                    _stop_receipt_value,
                )

                host_id, root_runner, child_runner = (letter * 32 for letter in "abc")
                store.set_host_id(root, host_id, workspace="/tmp/demo")
                store.set_runner_id(root, root_runner)
                child = store.create_conversation(
                    agent_id=AGENT_ID,
                    parent_conversation_id=root,
                    runner_id=child_runner if race == "unregistered_child" else root_runner,
                )
                children.append(child.id)
                if race == "unregistered_child":
                    store.set_host_id(child.id, host_id, workspace="/tmp/demo")
                    store.set_labels(
                        child.id,
                        {
                            _STOP_RECEIPT_LABEL: _stop_receipt_value(
                                child.id, host_id, child_runner
                            )
                        },
                    )
                else:
                    from omnigent.host.connect import HostProcess, _RunnerHandle
                    from omnigent.host.session_stop_tracking import SessionStopTracking
                    from omnigent.process_logging import process_log_dir
                    from tests._helpers.runner_lifetime import runner_lifetime_process

                    unbound = await client.patch(
                        f"/v1/sessions/{child.id}", json={"runner_id": ""}, headers=AS_ALICE
                    )
                    assert unbound.status_code == 200, unbound.text
                    assert store.get_conversation(child.id).runner_id is None
                    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runner-state"))
                    process = processes.enter_context(
                        runner_lifetime_process(
                            process_log_dir("runner"),
                            root_runner,
                            bootstrap=(
                                "from omnigent.runner.lifetime_lock import "
                                "acquire_runner_lifetime_lock\n"
                                "acquire_runner_lifetime_lock()\n"
                            ),
                        )
                    )
                    restarted_host = HostProcess.__new__(HostProcess)
                    restarted_host._session_stops = SessionStopTracking()
                    restarted_host._runners = {}
                    restarted_host._pending_runner_launches = {}
                    restarted_host._runner_stop_tasks = set()
                    if race == "runnerless_child_owner_stopped":
                        restarted_host._runners[root_runner] = _RunnerHandle(
                            process, tmp_path / "runner.log", session_id=root
                        )
                        tracking = restarted_host._session_stops
                        tracking.started(root, root_runner)
                        tracking.started(child.id, root_runner)
                        tracking.completed(root, root_runner)
                        assert tracking.status(root, root_runner) == "stopped"
                        assert tracking.status(child.id, root_runner) == "running"
                connection = SimpleNamespace(
                    host_id=host_id,
                    hello=SimpleNamespace(name="local", capabilities=[CAP_SESSION_STOP_STATUS]),
                    pending_stops={},
                    pending_runner_status={},
                    pending_session_stop_status={},
                )
                evidence = False
                probes = []

                async def answer_restarted_status(conn, frame):
                    status = await restarted_host._session_stop_status(
                        frame["session_id"], frame["runner_id"]
                    )
                    conn.pending_session_stop_status[frame["request_id"]].set_result(
                        {**frame, "status": status}
                    )

                def answer(conn, text):
                    frame = json.loads(text)
                    probes.append(frame)
                    if frame["kind"] == "host.runner_status":
                        conn.pending_runner_status[frame["request_id"]].set_result(
                            {
                                "status": "alive"
                                if race == "runnerless_child_owner_stopped"
                                else "dead"
                                if evidence and race == "unregistered_child"
                                else "unknown"
                            }
                        )
                    elif frame["kind"] == "host.session_stop_status":
                        if runnerless_case:
                            replies.append(
                                asyncio.create_task(answer_restarted_status(conn, frame))
                            )
                        else:
                            conn.pending_session_stop_status[frame["request_id"]].set_result(
                                {**frame, "status": "stopped" if evidence else "unknown"}
                            )
                    else:
                        assert frame["kind"] == "host.stop_runner"
                        conn.pending_stops[frame["request_id"]].set_result(
                            {"status": "stopped", "exit_confirmed": True}
                        )

                monkeypatch.setattr(
                    app.state.host_registry,
                    "get",
                    lambda candidate: connection if candidate == host_id else None,
                )
                monkeypatch.setattr(app.state.host_registry, "send_text", answer)
                url = f"/v1/projects/{project}/sessions:cleanup"
                refused = await client.post(url, headers=AS_ALICE)
                assert refused.status_code == 409, refused.text
                assert refused.json()["error"]["cleanup_code"] == "partly_completed"
                assert refused.json()["error"]["retryable"] is True
                assert _COMPLETION_CERTIFICATE_LABEL not in store.get_conversation(root).labels
                assert store.get_conversation(root).project_id == project
                if race == "runnerless_child_owner_stopped":
                    from omnigent.server.project_cleanup_walks import (
                        CleanupAncestry,
                        cleanup_walk_scope,
                    )
                    from omnigent.server.project_session_cleanup import (
                        cleanup_descendant_stop_confirmed,
                        query_session_stop_status,
                    )

                    assert process.poll() is None
                    with cleanup_walk_scope():
                        assert (
                            await query_session_stop_status(
                                store.get_conversation(root),
                                store,
                                app.state.host_registry,
                                record_receipt=True,
                            )
                            == "stopped"
                        )
                        target = store.get_conversation(child.id)
                        assert not await cleanup_descendant_stop_confirmed(
                            target, store, None, CleanupAncestry(store, {child.id: target})
                        )
                    assert store.get_conversation(root).labels[_STOP_RECEIPT_LABEL] == (
                        _stop_receipt_value(root, host_id, root_runner)
                    )
                    assert process.poll() is None
                    return
                if race == "runnerless_child":
                    process.kill()
                    await asyncio.to_thread(process.wait, timeout=5)
                    assert restarted_host._session_stops.status(root, root_runner) == "unknown"
                evidence = True
                response = await client.post(url, headers=AS_ALICE)
                assert response.status_code == 200 and not response.json()["remaining"], (
                    response.text
                )
                assert any(
                    frame["kind"] == "host.runner_status" and frame["runner_id"] == child_runner
                    if race == "unregistered_child"
                    else frame["kind"] == "host.session_stop_status"
                    and (frame["session_id"], frame["runner_id"]) == (child.id, root_runner)
                    for frame in probes
                )
                assert store.get_conversation(root).archived
                assert store.get_conversation(root).project_id is None
                assert store.get_conversation(child.id) is not None
                deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
                assert deleted.status_code == 200, deleted.text
                return
            if race == "certificate_forgery":
                response = await client.patch(
                    f"/v1/sessions/{root}",
                    headers=AS_ALICE,
                    json={"labels": {_COMPLETION_CERTIFICATE_LABEL: "forged"}},
                )
                assert response.status_code == 400, response.text
                assert "server-internal" in response.json()["error"]["message"]
                assert _COMPLETION_CERTIFICATE_LABEL not in store.get_conversation(root).labels
                return
            if race == "oversized_nest":
                from omnigent.db.db_models import SqlConversationMetadata
                from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS

                siblings = [
                    store.create_conversation(agent_id=AGENT_ID, project_id=project).id
                    for _ in range(MAX_SESSION_FAMILY_MEMBERS)
                ]
                with store._engine.begin() as db:
                    db.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id.in_([root, *siblings]))
                        .values(family_id=root)
                    )
                from tests._helpers.statements import is_write_statement, recorded_statements

                with recorded_statements(db_uri, own_work_only=True) as statements:
                    response = await client.post(
                        f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                    )
                assert response.status_code == 409, response.text
                assert response.json()["error"]["cleanup_code"] == "cleanup_family_too_large"
                assert response.json()["error"]["retryable"] is False
                assert "100-member" in response.json()["error"]["message"]
                assert not any(is_write_statement(sql) for sql in statements)
                assert all(
                    not member.archived and member.project_id == project
                    for member in store.get_conversations([root, *siblings]).values()
                )
                return
            if race in {"combined", "two_members"} or sibling_case:
                import json
                from types import SimpleNamespace

                if race == "two_members" or sibling_case:
                    second = store.create_conversation(
                        agent_id=AGENT_ID, project_id=project, conversation_id="f" * 32
                    )
                    assert root < second.id
                    roots.append(second.id)
                    if sibling_case:
                        store.add_new_sibling(root, second.id, user_id=ALICE, move_existing=True)
                host_id = "a" * 32
                runner_ids = [letter * 32 for letter in "bc"[: len(roots)]]
                sharers: list[str] = []
                child_count = sibling_child_count if sibling_case else CLEANUP_WALK_MEMBER_CAP
                for group_index, (member_id, runner_id) in enumerate(
                    zip(roots, runner_ids, strict=True)
                ):
                    store.set_host_id(member_id, host_id, workspace="/tmp/demo")
                    store.set_runner_id(member_id, runner_id)
                    parent_id = member_id
                    for index in range(child_count):
                        child = store.create_conversation(
                            agent_id=AGENT_ID,
                            parent_conversation_id=member_id if sibling_case else parent_id,
                            runner_id=f"{group_index * CLEANUP_WALK_MEMBER_CAP + index + 1:032x}",
                        )
                        store.set_host_id(child.id, host_id, workspace="/tmp/demo")
                        children.append(child.id)
                        common._session_status_cache[child.id] = "running"
                        parent_id = child.id
                    group_sharers = [
                        store.create_conversation(agent_id=AGENT_ID, runner_id=runner_id).id
                        for _ in range(0 if sibling_case else CLEANUP_WALK_MEMBER_CAP - 1)
                    ]
                    sharers.extend(group_sharers)
                    for session_id in [member_id, *group_sharers]:
                        store.set_session_live_status(session_id, "running")
                    common._session_status_cache[member_id] = "running"
                connection = app.state.host_registry.register(
                    host_id,
                    SimpleNamespace(),
                    HostHelloFrame(version="test", frame_protocol_version=1, name="example"),
                    ALICE,
                )
                host_stops = []

                async def acknowledge_stops():
                    while (outbound := await connection.outbound_queue.get()) is not None:
                        frame = json.loads(outbound.data)
                        if frame["kind"] == "host.runner_status":
                            connection.pending_runner_status[frame["request_id"]].set_result(
                                {"status": "dead"}
                            )
                            continue
                        assert frame["kind"] == "host.stop_runner"
                        assert frame["runner_id"] in runner_ids and frame["stop_evidence"] is True
                        host_stops.append(frame)
                        connection.pending_stops[frame["request_id"]].set_result(
                            {"status": "stopped", "exit_confirmed": True}
                        )

                replies.append(asyncio.create_task(acknowledge_stops()))
                url = f"/v1/projects/{project}/sessions:cleanup"
                if race == "two_members":
                    request = Request({"type": "http", "app": app, "headers": []})
                    destination = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
                    # This lower-level attempt starts with a single-member allowance.
                    with cleanup_walk_scope(
                        budget=CleanupBudget(
                            teardown_allowance=CleanupTeardownAllowance(
                                statements_left=2048, keys_left=2048
                            )
                        )
                    ):
                        member = store.get_conversation(root)
                        await apply_project_family_cleanup(
                            request,
                            ALICE,
                            destination,
                            root,
                            [member],
                            [],
                            store,
                            wait_for_stop=True,
                            expected_members=[member],
                        )
                        with pytest.raises(CleanupPending):
                            await archive_project_member(
                                request,
                                ALICE,
                                destination,
                                store.get_conversation(roots[1]),
                                store,
                                wait_for_stop=True,
                            )
                    assert store.count_project_members(project) == 1
                    first, pending = (store.get_conversation(member_id) for member_id in roots)
                    assert first.archived and first.project_id is None
                    assert not pending.archived and pending.project_id == project
                    assert len(host_stops) == 1
                    assert set(stopped) == {root, *children[:CLEANUP_WALK_MEMBER_CAP]}
                previous_remaining = len(roots)
                previous_certified = 0
                request_limit = 2 if sibling_case else 3 if race == "combined" else 1
                for attempt in range(request_limit):
                    queries: list[tuple[str, str, str]] = []
                    checked_budgets = []

                    def record_member_work(
                        _conn,
                        _cursor,
                        statement,
                        params,
                        _ctx,
                        _many,
                        *,
                        queries=queries,
                        checked_budgets=checked_budgets,
                    ):
                        budget = current_cleanup_budget()
                        snapshots = tuple(budget.descendant_snapshots) if budget else ()
                        if (
                            root in snapshots
                            and (current_query_name() or "").endswith("get_conversations")
                            and budget not in checked_budgets
                        ):
                            checked_budgets.append(budget)
                        queries.append(
                            (current_query_name() or "", statement, repr((snapshots, params)))
                        )

                    sa.event.listen(engine, "before_cursor_execute", record_member_work)
                    try:
                        response = await client.post(url, headers=AS_ALICE)
                    finally:
                        sa.event.remove(engine, "before_cursor_execute", record_member_work)
                    if sibling_case:
                        remaining = store.count_project_members(project)
                        certified = sum(
                            bool(
                                store.get_conversation(member_id).labels.get(
                                    _COMPLETION_CERTIFICATE_LABEL
                                )
                            )
                            for member_id in roots
                        )
                        assert certified > previous_certified or remaining < previous_remaining
                        previous_certified, previous_remaining = certified, remaining
                        if attempt == 0 and (
                            sibling_child_count == 16 or race.endswith("changed")
                        ):
                            assert response.status_code == 409, response.text
                            assert remaining == 2 and certified == 1 and failed_child
                            assert (
                                _COMPLETION_CERTIFICATE_LABEL
                                not in store.get_conversation(roots[1]).labels
                            )
                            if race.endswith("changed"):
                                child = store.create_conversation(
                                    agent_id=AGENT_ID,
                                    parent_conversation_id=root,
                                    runner_id="e" * 32,
                                )
                                store.set_host_id(child.id, host_id, workspace="/tmp/demo")
                                children.append(child.id)
                                common._session_status_cache[child.id] = "running"
                            continue
                        assert response.status_code == 200, response.text
                        if attempt == 1:
                            root_archives = [
                                sql
                                for operation, sql, params in queries
                                if operation.endswith("archive_project_member") and root in params
                            ]
                            if race.endswith("changed"):
                                assert root_archives
                            else:
                                assert not root_archives, (
                                    "certified sibling charged a full teardown"
                                )
                                root_reads = [
                                    sql
                                    for operation, sql, params in queries
                                    if root in params
                                    and operation.rsplit(".", 1)[-1]
                                    in {"list_child_conversation_ids_page", "get_conversations"}
                                    and sql.lstrip().upper().startswith("SELECT")
                                ]
                                assert len(root_reads) == 20
                                assert checked_budgets[-1].keys_left == 0
                                assert checked_budgets[-1].statements_left == 0
                        assert remaining == 0
                        break
                    assert response.status_code == 200 and not response.json()["remaining"], (
                        response.text
                    )
                assert response.status_code == 200 and not response.json()["remaining"], (
                    response.text
                )
                assert len(host_stops) == len(roots)
                assert set(stopped) == {*roots, *children}
                for member_id in roots:
                    member = store.get_conversation(member_id)
                    assert member.archived and member.project_id is None
                for session_id in [*children, *sharers]:
                    member = store.get_conversation(session_id)
                    assert member is not None and not member.archived and member.project_id is None
                deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
                assert deleted.status_code == 200, deleted.text
                return
            if race == "reserve":
                from tests._helpers.statements import recorded_statements

                request = Request({"type": "http", "app": app, "headers": []})
                destination = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
                with (
                    cleanup_walk_scope(
                        budget=CleanupBudget(
                            teardown_allowance=CleanupTeardownAllowance(statements_left=339)
                        )
                    ),
                    recorded_statements(db_uri, own_work_only=True) as statements,
                ):
                    with pytest.raises(CleanupPending):
                        await archive_project_member(
                            request,
                            ALICE,
                            destination,
                            store.get_conversation(root),
                            store,
                            wait_for_stop=True,
                        )
                current = store.get_conversation(root)
                assert not current.archived and current.project_id == project
                assert not any("UPDATE conversations" in sql for sql in statements)
                assert not stopped
            else:
                if race == "overflow_evidence":
                    import json
                    from types import SimpleNamespace

                    from omnigent.stores.conversation_store import (
                        PROJECT_CLEANUP_CLEARED_LABEL_KEY,
                        cleared_runner_receipt_value,
                    )

                    # Stops route by binding, so the idle child's only evidence is its receipt.
                    set_runner_client(None)
                    host_id = "a" * 32
                    store.set_host_id(root, host_id, workspace="/tmp/demo")
                    store.set_runner_id(root, "b" * 32)
                    cleared = store.create_conversation(
                        agent_id=AGENT_ID,
                        parent_conversation_id=root,
                        host_id=host_id,
                        workspace="/tmp/demo",
                    )
                    receipt = cleared_runner_receipt_value(
                        cleared.id, cleared.host_id, cleared.workspace, cleared.git_branch
                    )
                    store.set_labels(cleared.id, {PROJECT_CLEANUP_CLEARED_LABEL_KEY: receipt})
                    connection = app.state.host_registry.register(
                        host_id,
                        SimpleNamespace(),
                        HostHelloFrame(version="test", frame_protocol_version=1, name="example"),
                        ALICE,
                    )

                    async def acknowledge_root_stop():
                        while (outbound := await connection.outbound_queue.get()) is not None:
                            frame = json.loads(outbound.data)
                            if frame["kind"] == "host.runner_status":
                                connection.pending_runner_status[frame["request_id"]].set_result(
                                    {"status": "unknown"}
                                )
                                continue
                            assert frame["kind"] == "host.stop_runner"
                            host_stops.append(frame)
                            connection.pending_stops[frame["request_id"]].set_result(
                                {"status": "stopped", "exit_confirmed": True}
                            )

                    host_stops = []
                    replies.append(asyncio.create_task(acknowledge_root_stop()))
                sa.event.listen(engine, "before_cursor_execute", race_archive)
                try:
                    response = await client.post(
                        f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                    )
                finally:
                    sa.event.remove(engine, "before_cursor_execute", race_archive)
                assert injected
                current = store.get_conversation(root)
                if race.startswith("overflow"):
                    assert response.status_code == 200 and response.json()["remaining"], (
                        response.text
                    )
                    assert current.archived and current.project_id == project
                    assert _COMPLETION_CERTIFICATE_LABEL not in current.labels
                    if race == "overflow":
                        assert stopped == [root]
                    else:
                        # The validated child's receipt stands in, so the root's runner stops.
                        assert [frame["runner_id"] for frame in host_stops] == ["b" * 32]
                elif race == "pause":
                    assert response.status_code == 409, response.text
                    assert response.json()["error"]["retryable"] is True
                    assert current.archived and current.project_id == project
                    assert failed_child and not stopped
            if race in {"pause", "reserve"}:
                response = await client.post(
                    f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                )
            if not race.startswith("overflow"):
                assert response.status_code == 200 and not response.json()["remaining"], (
                    response.text
                )
                assert set(stopped) == set(children)
                assert store.get_conversation(root).project_id is None
    finally:
        set_runner_client(previous_client)
        for member_id in roots:
            common._session_status_cache.pop(member_id, None)
        for child_id in children:
            common._session_status_cache.pop(child_id, None)
        if race in {"combined", "two_members", "overflow_evidence"} or sibling_case:
            app.state.host_registry.deregister("a" * 32)
        await asyncio.gather(*replies)
        processes.close()
        app.state.factory.close()


def test_cleanup_family_projection_recovers_missing_history(
    db_uri: str,
) -> None:
    from omnigent.db.db_models import SqlConversation

    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(agent_id=AGENT_ID)
    sibling = store.create_conversation(agent_id=AGENT_ID, labels={"wanted": "value"})
    store.add_new_sibling(root.id, sibling.id, user_id=ALICE, move_existing=True)
    store.set_labels(sibling.id, {f"unrelated.{i}": "x" for i in range(256)})
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(sa.delete(SqlConversation).where(SqlConversation.id == root.id))
    reads: list[str] = []

    def record(_conn, _cursor, statement, _params, _ctx, _many):
        sql = " ".join(statement.lower().replace('"', "").split())
        if sql.startswith("select") and "conversation_labels" in sql:
            reads.append(sql)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        members = store.get_project_cleanup_family(root.id, label_keys=("wanted",))
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert [member.id for member in members] == [sibling.id]
    assert members[0].labels == {"wanted": "value"}
    assert reads and all(".key in (" in sql for sql in reads)


@pytest.mark.parametrize("split_database", [False, True])
def test_cleanup_archive_holds_project_lock_through_write(
    tmp_path: Path, split_database: bool
) -> None:
    from sqlalchemy.exc import OperationalError

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}" if split_database else None,
    )
    projects = SqlAlchemyProjectStore(store.storage_location)
    projects.create("a" * 32, "Board", None)
    projects.create("b" * 32, "Other board", None)
    session = store.create_conversation(project_id="a" * 32)
    probe = sa.create_engine(store._engine.url, connect_args={"timeout": 0})
    attempts: list[OperationalError | None] = []

    def try_move(_connection, _cursor, statement, _params, _ctx, _many):
        if not statement.lower().startswith("update conversations set"):
            return
        try:
            with probe.begin() as connection:
                connection.execute(
                    sa.update(SqlConversationMetadata)
                    .where(SqlConversationMetadata.id == session.id)
                    .values(project_id="b" * 32)
                )
        except OperationalError as error:
            attempts.append(error)
        else:
            attempts.append(None)

    sa.event.listen(store._conv_engine, "before_cursor_execute", try_move)
    try:
        assert store.archive_conversation_if_project(session.id, expected_project_id="a" * 32)
    finally:
        sa.event.remove(store._conv_engine, "before_cursor_execute", try_move)
        probe.dispose()
    assert len(attempts) == 1 and isinstance(attempts[0], OperationalError)
    assert "locked" in str(attempts[0]).lower()
    assert store.set_conversation_project(session.id, "b" * 32)
    assert not store.archive_conversation_if_project(session.id, expected_project_id="a" * 32)


@pytest.mark.asyncio
async def test_cleanup_routes_side_chat_by_projected_ancestor_labels(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes import _host_launch
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
    from omnigent.stores.host_store import HostStore

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "remote", ALICE)
    app.state.host_store = hosts
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(app.state.host_registry, "get", lambda _: None)
    try:
        async with _client(app) as client:
            archived, project = await _seed(db_uri, client, opted_in=True, level=None)
            store.update_conversation(archived, archived=True)
            source = store.create_conversation(agent_id=AGENT_ID)
            store.set_host_id(source.id, host_id, workspace="/tmp/demo")
            store.set_runner_id(source.id, runner_id)
            side = store.create_conversation(
                agent_id=AGENT_ID,
                project_id=project,
                runner_id=runner_id,
                labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source.id},
            )
            store.set_labels(side.id, {f"unrelated.{i}": "x" for i in range(256)})
            url = f"/v1/projects/{project}/sessions:cleanup"
            first = await client.post(url, headers=AS_ALICE)
            assert first.status_code == 200 and first.json()["remaining"] is True
            remote = await client.post(url, headers=AS_ALICE)
            assert remote.status_code == 400, remote.text
            assert remote.json()["error"]["slice_key"] == host_id
            assert remote.json()["error"]["replay_safe"] is True
            current = store.get_conversation(side.id)
            assert current is not None and not current.archived and current.project_id == project
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", [True, False], ids=["cleanup", "ordinary"])
async def test_archive_stop_runner_routing_uses_projected_labels(
    db_uri: str, cleanup: bool
) -> None:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.project_cleanup_walks import cleanup_walk_scope
    from omnigent.server.routes._sessions import common

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(agent_id=AGENT_ID, runner_id="a" * 32)
    store.update_conversation(session.id, archived=True)
    store.set_labels(session.id, {f"unrelated.{i}": "x" for i in range(256)})
    router = RunnerRouter(registry=TunnelRegistry(), conversation_store=store)
    common._session_status_cache[session.id] = "running"
    engine = get_or_create_engine(db_uri)
    reads: list[str] = []

    def record(_conn, _cursor, statement, _params, _ctx, _many):
        sql = " ".join(statement.lower().replace('"', "").split())
        if sql.startswith("select") and "conversation_labels" in sql:
            reads.append(sql)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        with cleanup_walk_scope():
            stopped = await orchestration._archive_stop(
                session.id, store, router, host_registry=None, require_stop_ack=cleanup
            )
            assert stopped is False
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
        common._session_status_cache.pop(session.id, None)
    assert reads
    projected_reads = [sql for sql in reads if ".key in (" in sql]
    assert projected_reads == (reads if cleanup else []), reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "walk_kind",
    ["descendants", "runner_statuses", "failed_restart", "recovery_pause", "factory_off_rejected"],
)
async def test_cleanup_walks_resume_with_a_total_read_budget(
    runtime_init: None, db_uri: str, walk_kind: str
) -> None:
    import json
    from types import SimpleNamespace

    import httpx

    from omnigent.host.frames import HostHelloFrame
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.host_session_recovery import HostSessionRecoverer
    from omnigent.server.project_cleanup_walks import (
        CLEANUP_WALK_MEMBER_CAP,
        CLEANUP_WALK_PAYLOAD_BYTES,
        CleanupBudget,
        CleanupCollectionTooLarge,
        CleanupPending,
        cleanup_walk_scope,
        descendant_walks,
        runner_status_walks,
    )
    from omnigent.server.routes._sessions import common
    from omnigent.stores.host_store import HostStore
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyConversationStore(db_uri)
    runner_id, host_id = "a" * 32, "b" * 32
    root = store.create_conversation(agent_id=AGENT_ID, runner_id=runner_id)
    children = {
        store.create_conversation(
            agent_id=AGENT_ID, parent_conversation_id=root.id, runner_id=runner_id
        ).id
        for _ in range(
            1
            if walk_kind in {"failed_restart", "recovery_pause", "factory_off_rejected"}
            else CLEANUP_WALK_MEMBER_CAP - 1
        )
    }
    for session_id in {root.id, *children}:
        store.set_host_id(session_id, host_id, workspace="/tmp/demo")
        store.set_session_live_status(session_id, "running")
        common._session_status_cache[session_id] = "running"
    frames = []
    registry = HostRegistry()
    connection = registry.register(
        host_id,
        SimpleNamespace(),
        HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="example",
            capabilities=["session_stop_status"],
        ),
        ALICE,
    )

    async def answer_host():
        while (outbound := await connection.outbound_queue.get()) is not None:
            frame = json.loads(outbound.data)
            frames.append(frame)
            if frame["kind"] == "host.session_stop_status":
                connection.pending_session_stop_status[frame["request_id"]].set_result(
                    {**frame, "runner_id": runner_id, "status": "running"}
                )
            else:
                assert frame["kind"] == "host.stop_runner"
                connection.pending_stops[frame["request_id"]].set_result(
                    {
                        "status": "failed"
                        if walk_kind in {"failed_restart", "factory_off_rejected"}
                        else "stopped",
                        "exit_confirmed": walk_kind
                        not in {"failed_restart", "factory_off_rejected"},
                    }
                )

    host_peer = asyncio.create_task(answer_host())
    router = RunnerRouter(registry=TunnelRegistry(), conversation_store=store)
    recoverer = HostSessionRecoverer(store, registry, HostStore(db_uri), router, None)

    async def consume():
        if walk_kind == "descendants":
            return await orchestration._best_effort_stop(root.id, store, None, cleanup=True)
        return await orchestration._stop_host_runner_intentionally(
            root.id,
            host_id,
            runner_id,
            registry,
            store,
            host_session_recoverer=recoverer,
            cleanup_ack=walk_kind != "factory_off_rejected",
        )

    from omnigent.runtime import get_runner_client, set_runner_client

    previous_client = get_runner_client()
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        base_url="https://runner.example.com",
    )
    set_runner_client(runner_client)
    try:
        if walk_kind == "failed_restart":
            store.update_conversation(root.id, archived=True)
            with cleanup_walk_scope():
                prepared = await orchestration._prepare_cleanup_descendant_stop(root.id, store)
                assert not await orchestration._archive_stop(
                    root.id,
                    store,
                    None,
                    registry,
                    require_stop_ack=True,
                    cleanup_descendant_ids=prepared,
                )
            assert root.id not in descendant_walks and runner_id not in runner_status_walks
            store.update_conversation(root.id, archived=False)
            child = store.create_conversation(agent_id=AGENT_ID, parent_conversation_id=root.id)
            sharer = store.create_conversation(agent_id=AGENT_ID, runner_id=runner_id)
            with cleanup_walk_scope():
                prepared = await orchestration._prepare_cleanup_descendant_stop(root.id, store)
                assert set(prepared) == children | {child.id}
                assert sharer.id in runner_status_walks[runner_id].statuses
            return
        if walk_kind in {"recovery_pause", "factory_off_rejected"}:
            from omnigent.db import current_query_name
            from omnigent.db.db_models import SqlConversationLabel
            from omnigent.session_recovery import RECOVERY_LABEL_PREFIX, SessionRecovery

            members = {root.id, *children}
            for session_id in members:
                assert store.replace_session_recovery(
                    session_id,
                    None,
                    SessionRecovery(
                        host_id, runner_id, 1, phase="active", response_id=f"response-{session_id}"
                    ),
                )
                common._runner_relay_tasks[session_id] = common._RelayHandle(
                    runner_id,
                    asyncio.current_task(),
                    asyncio.Event(),
                    intentional_stop_turn_ended=True,
                )
            if walk_kind == "factory_off_rejected":
                assert not FeatureFlags("").enabled_for(Feature.FACTORY, ALICE)
                try:
                    assert not await consume()
                    assert len(frames) == 1
                    for session_id in members:
                        assert session_id not in common._intentional_stop_sessions
                        assert not common._runner_relay_tasks[
                            session_id
                        ].intentional_stop_turn_ended
                        assert store.get_session_recovery(session_id).phase == "stopped"
                finally:
                    for session_id in members:
                        common._runner_relay_tasks.pop(session_id, None)
                return
            engine = get_or_create_engine(db_uri)
            probe = sa.create_engine(db_uri)
            attempts = 0

            def race_recovery(_conn, _cursor, statement, _params, _ctx, _many):
                nonlocal attempts
                if statement.upper() != "BEGIN IMMEDIATE" or not (
                    current_query_name() or ""
                ).endswith("replace_session_recovery"):
                    return
                attempts += 1
                if attempts != 2:
                    return
                recoveries = {
                    session_id: store.get_session_recovery(session_id) for session_id in members
                }
                assert sorted(recovery.phase for recovery in recoveries.values()) == [
                    "active",
                    "stopped",
                ]
                assert not frames
                for session_id in members:
                    assert common._intentional_stop_sessions[session_id] == runner_id
                    assert not common._runner_relay_tasks[session_id].intentional_stop_turn_ended
                pending = next(
                    session_id
                    for session_id, recovery in recoveries.items()
                    if recovery.phase == "active"
                )
                with probe.begin() as transaction:
                    transaction.execute(
                        sa.update(SqlConversationLabel)
                        .where(
                            SqlConversationLabel.conversation_id == pending,
                            SqlConversationLabel.key == RECOVERY_LABEL_PREFIX + "attempts",
                        )
                        .values(value="1")
                    )

            sa.event.listen(engine, "before_cursor_execute", race_recovery)
            try:
                with cleanup_walk_scope(budget=CleanupBudget(statements_left=72)):
                    with pytest.raises(CleanupPending):
                        await consume()
                assert attempts >= 3 and not frames
                for session_id in members:
                    assert session_id not in common._intentional_stop_sessions
                    assert common._runner_relay_tasks[session_id].intentional_stop_turn_ended
                    assert store.get_session_recovery(session_id).phase == "active"
                assert sum(store.get_session_recovery(key).attempts for key in members) == 1
                recoverer.record_interruption(store.get_conversation(root.id))
                recovery = store.get_session_recovery(root.id)
                assert recovery.phase == "pending"
                assert recovery.response_id == f"response-{root.id}"
            finally:
                sa.event.remove(engine, "before_cursor_execute", race_recovery)
                probe.dispose()
                for session_id in members:
                    common._runner_relay_tasks.pop(session_id, None)
            return
        calls = 0
        while True:
            calls += 1
            with cleanup_walk_scope() as budget, recorded_statements(db_uri) as statements:
                if calls == 1:
                    budget.keys_left = CLEANUP_WALK_MEMBER_CAP // 2
                try:
                    result = await consume()
                except CleanupPending:
                    assert budget.progressed
                    assert not frames
                    walk = (
                        descendant_walks[root.id]
                        if walk_kind == "descendants"
                        else runner_status_walks[runner_id]
                    )
                    assert walk.payload_bytes <= CLEANUP_WALK_PAYLOAD_BYTES
                else:
                    assert (
                        result is True
                        if walk_kind == "runner_statuses"
                        else set(result) == children
                    )
                    break
                finally:
                    # Count actual consumer SQL, including recovery and settlement writes.
                    work = [sql for sql in statements if not sql.startswith("PRAGMA ")]
                    assert len(work) + len(frames) <= 1024 - budget.statements_left
                    assert 0 <= budget.keys_left <= 500
                    assert 0 <= budget.statements_left <= 1024
            assert calls < 10
        assert calls >= 2
        assert len(frames) == (1 if walk_kind == "runner_statuses" else 0)
        if walk_kind == "runner_statuses":
            assert any("UPDATE omnigent_conversation_metadata" in sql for sql in statements)
            for session_id in {root.id, *children}:
                assert store.get_session_recovery(session_id).phase == "stopped"
                assert store.get_conversation(session_id).live_status == "idle"
        descendant_walks.pop(root.id, None)
        runner_status_walks.pop(runner_id, None)
        for _ in range(2):
            store.create_conversation(
                agent_id=AGENT_ID, parent_conversation_id=root.id, runner_id=runner_id
            )
        frames.clear()
        with cleanup_walk_scope(), recorded_statements(db_uri) as statements:
            with pytest.raises(CleanupCollectionTooLarge) as refusal:
                await consume()
        assert refusal.value.fields["retryable"] is False
        assert not frames
        assert not any(
            sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for sql in statements
        )
        assert root.id not in descendant_walks and runner_id not in runner_status_walks
    finally:
        set_runner_client(previous_client)
        await runner_client.aclose()
        for session_id in {root.id, *children}:
            common._session_status_cache.pop(session_id, None)
        descendant_walks.pop(root.id, None)
        runner_status_walks.pop(runner_id, None)
        registry.deregister(host_id)
        await host_peer
        await router.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "cleanup", "expected"),
    [
        ("failed", False, False),
        ("malformed", False, True),
        ("stopped", True, True),
        ("legacy", True, False),
    ],
)
async def test_cleanup_acknowledgements_preserve_default_stop_contract(
    status: str, cleanup: bool, expected: bool
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.helpers import _stop_session_host_runner

    connection = SimpleNamespace(pending_stops={})

    def send(conn, text):
        frame = json.loads(text)
        conn.pending_stops[frame["request_id"]].set_result(
            {
                "status": "stopped" if status == "legacy" else status,
                "exit_confirmed": None if status == "legacy" else status == "stopped",
                "error": "unknown runner: runner",
            }
        )

    registry = SimpleNamespace(get=lambda _: connection, send_text=send)
    assert (
        await _stop_session_host_runner(
            "session",
            "host",
            "runner",
            registry,
            expect_already_stopped=True,
            cleanup_ack=cleanup,
        )
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "lost_acknowledgement",
        "stop_timeout",
        "oversized_family",
        "oversized_runner",
        "normal_exit",
        "expired_sharer_archive",
        "host_restarted",
        "host_restarted_exited",
        "host_restarted_live_lock",
        "host_restarted_lost_reply",
        "host_restarted_replaced_lock",
        "generation_mismatch",
        "generation_changed",
        "generation_changed_before_detach",
        "running",
        "unknown",
        "disconnected",
        "timeout",
        "non_owner",
        "upgrade",
        "missing_runner",
        "cleared_runner",
        "preflight_chains",
        "unrelated_busy_host",
        "pending_generation",
    ],
)
async def test_cleanup_recovers_exact_session_stop_status(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    import json
    import subprocess
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import Mock

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.host.connect import HostProcess, _RunnerHandle
    from omnigent.host.frames import (
        CAP_SESSION_STOP_STATUS,
        HostHelloFrame,
        HostSessionStopStatusFrame,
        HostSessionStopStatusResultFrame,
        HostStopRunnerFrame,
        decode_host_frame,
        encode_host_frame,
    )
    from omnigent.host.session_stop_tracking import SessionStopTracking
    from omnigent.process_logging import process_log_dir
    from omnigent.runner.lifetime_lock import runner_lifetime_lock_path
    from omnigent.server.project_cleanup_walks import (
        CLEANUP_MEMBER_TEARDOWN_KEYS,
        current_cleanup_budget,
    )
    from omnigent.server.project_session_cleanup import _STOP_RECEIPT_LABEL, _stop_receipt_value
    from omnigent.server.routes import _host_launch
    from omnigent.server.routes._sessions import helpers
    from omnigent.stores.host_store import HostStore
    from tests._helpers.runner_lifetime import runner_lifetime_process
    from tests._helpers.statements import recorded_statements
    from tests.server.test_factory_access import BOB

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runner-state"))
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "local", ALICE)
    app.state.host_store = hosts
    connection = SimpleNamespace(
        host_id=host_id,
        hello=SimpleNamespace(
            name="local", version="test", capabilities=[CAP_SESSION_STOP_STATUS]
        ),
        pending_stops={},
        pending_runner_status={},
        pending_session_stop_status={},
    )
    now = [0.0]
    tracking = SessionStopTracking(timer=lambda: now[0])
    host = HostProcess.__new__(HostProcess)
    host._session_stops = tracking
    host._runners = {}
    host._pending_runner_launches = {}
    host._runner_stop_tasks = set()
    host._chrome_browser = None
    host._maintenance_janitor = None
    process = Mock(spec=subprocess.Popen)
    process.poll.return_value = None
    process.wait.side_effect = subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0)
    ordinary_archive = False
    recovered = False
    reply_sent = False
    sent: list[str] = []
    replies: set[asyncio.Task[None]] = set()
    processes = ExitStack()
    lock_process = None
    busy_states = {"unrelated_busy_host", "pending_generation"}
    busy_entered, busy_released = threading.Event(), threading.Event()
    busy_task = peer = spawn = None
    stop_results = []
    lock_states = {
        "stop_timeout",
        "host_restarted_exited",
        "host_restarted_live_lock",
        "host_restarted_lost_reply",
        "host_restarted_replaced_lock",
    }
    lock_bootstrap = (
        "from omnigent.runner.lifetime_lock import acquire_runner_lifetime_lock\n"
        "acquire_runner_lifetime_lock()\n"
    )

    async def answer_status(conn, frame):
        nonlocal reply_sent
        result = HostSessionStopStatusResultFrame(
            request_id=frame.request_id,
            session_id=frame.session_id,
            runner_id="d" * 32
            if state == "generation_mismatch" and not recovered
            else frame.runner_id,
            status=await host._session_stop_status(frame.session_id, frame.runner_id)
            if state in {"expired_sharer_archive", "host_restarted"} | lock_states | busy_states
            else tracking.status(frame.session_id, frame.runner_id),
        )
        if state == "host_restarted_lost_reply" and not recovered:
            assert result.status == "stopped"
            return
        if state == "generation_changed" and not recovered:
            store.replace_runner_id(root, "f" * 32)
        reply_sent = True
        decoded = decode_host_frame(encode_host_frame(result))
        assert isinstance(decoded, HostSessionStopStatusResultFrame)
        conn.pending_session_stop_status[frame.request_id].set_result(vars(decoded))

    async def answer_stop(conn, frame):
        result = await host._handle_stop(frame)
        stop_results.append(result)
        decoded = decode_host_frame(encode_host_frame(result))
        conn.pending_stops[frame.request_id].set_result(vars(decoded))

    def send(conn, text):
        raw = json.loads(text)
        sent.append(raw["kind"])
        frame = decode_host_frame(text)
        if isinstance(frame, HostSessionStopStatusFrame):
            budget = current_cleanup_budget()
            key_limit = (
                CLEANUP_MEMBER_TEARDOWN_KEYS
                if "host.stop_runner" in sent or state == "preflight_chains"
                else 500
            )
            assert budget is not None and budget.keys_left < key_limit
            if state == "timeout" and not recovered:
                return
            replies.add(asyncio.create_task(answer_status(conn, frame)))
        elif isinstance(frame, HostStopRunnerFrame) and state == "stop_timeout":
            replies.add(asyncio.create_task(answer_stop(conn, frame)))
        elif raw["kind"] == "host.runner_status":
            conn.pending_runner_status[raw["request_id"]].set_result({"status": "unknown"})
        elif state == "lost_acknowledgement":
            tracking.stopping(root, runner_id)
            tracking.completed(root, runner_id)
        elif ordinary_archive:
            tracking.stopping(root, runner_id)
            tracking.completed(root, runner_id)
            conn.pending_stops[raw["request_id"]].set_result({"status": "stopped"})
        else:
            conn.pending_stops[raw["request_id"]].set_result({"status": "failed"})

    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(
        sessions_facade, "_HOST_RUNNER_STATUS_TIMEOUT_S", 0.25 if state in lock_states else 0.01
    )
    monkeypatch.setattr(
        helpers, "_STOP_RUNNER_RESULT_TIMEOUT_S", 0.25 if state == "stop_timeout" else 0.01
    )
    if state in busy_states:
        connection = app.state.host_registry.register(
            host_id,
            SimpleNamespace(),
            HostHelloFrame(
                version="test",
                frame_protocol_version=1,
                name="local",
                capabilities=[CAP_SESSION_STOP_STATUS],
            ),
            ALICE,
        )

        async def answer_registered():
            while (outbound := await connection.outbound_queue.get()) is not None:
                frame = decode_host_frame(outbound.data)
                sent.append(json.loads(outbound.data)["kind"])
                if isinstance(frame, HostSessionStopStatusFrame):
                    await answer_status(connection, frame)
                elif isinstance(frame, HostStopRunnerFrame):
                    await answer_stop(connection, frame)
                else:
                    connection.pending_runner_status[frame.request_id].set_result(
                        {"status": "unknown"}
                    )

        peer = asyncio.create_task(answer_registered())
    else:
        monkeypatch.setattr(app.state.host_registry, "send_text", send)
        monkeypatch.setattr(
            app.state.host_registry,
            "get",
            lambda candidate: (
                connection
                if candidate == host_id and (state != "disconnected" or recovered)
                else None
            ),
        )
    engine = get_or_create_engine(db_uri)
    probe = sa.create_engine(db_uri)

    def replace_before_detach(_conn, _cursor, statement, _params, _ctx, _many):
        from omnigent.db import current_query_name

        if (
            state == "generation_changed_before_detach"
            and reply_sent
            and not recovered
            and statement.upper() == "BEGIN IMMEDIATE"
            and (current_query_name() or "").endswith("move_session")
        ):
            with probe.begin() as transaction:
                transaction.execute(
                    sa.update(SqlConversationMetadata)
                    .where(SqlConversationMetadata.id == root)
                    .values(runner_id="f" * 32)
                )

    sa.event.listen(engine, "before_cursor_execute", replace_before_detach)
    try:
        async with _client(app) as client:
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            if state == "preflight_chains":
                assert store.set_conversation_project(root, None)
                leaves = []
                for index in range(23):
                    generation = f"{index + 100:032x}"
                    ancestor = store.create_conversation(
                        agent_id=AGENT_ID,
                        runner_id=generation,
                        host_id=host_id,
                        workspace="/tmp/demo",
                    )
                    for depth in range(15):
                        is_leaf = depth == 14
                        ancestor = store.create_conversation(
                            kind="sub_agent",
                            agent_id=AGENT_ID,
                            parent_conversation_id=ancestor.id,
                            runner_id=generation,
                            conversation_id=f"{index + 1:032x}" if is_leaf else None,
                            project_id=project if is_leaf else None,
                        )
                    store.update_conversation(ancestor.id, archived=index != 21)
                    tracking.started(ancestor.id, generation)
                    tracking.completed(ancestor.id, generation)
                    leaves.append(ancestor.id)
                url = f"/v1/projects/{project}/sessions:cleanup"
                response = await client.post(url, headers=AS_ALICE)
                assert response.status_code == 200, response.text
                assert response.json()["progressed"] is True
                assert response.json()["remaining_members"] == 2
                cutoff = store.get_conversation(leaves[21])
                assert cutoff is not None and not cutoff.archived and cutoff.project_id == project
                assert all(store.get_conversation(leaf).project_id is None for leaf in leaves[:21])
                response = await client.post(url, headers=AS_ALICE)
                assert response.status_code == 200, response.text
                assert response.json()["remaining_members"] == 0
                assert response.json()["remaining"] is False
                assert all(
                    store.get_conversation(leaf).archived
                    and store.get_conversation(leaf).project_id is None
                    for leaf in leaves
                )
                deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
                assert deleted.status_code == 200, deleted.text
                return
            store.set_host_id(root, host_id, workspace="/tmp/demo")
            store.set_runner_id(root, runner_id)
            store.update_conversation(
                root,
                archived=state
                not in {
                    "lost_acknowledgement",
                    "stop_timeout",
                    "oversized_family",
                    "oversized_runner",
                    "missing_runner",
                    "cleared_runner",
                    "unrelated_busy_host",
                    "pending_generation",
                },
            )
            tracking.started(root, runner_id)
            if state == "unrelated_busy_host":
                exited = Mock(spec=subprocess.Popen)
                exited.poll.return_value = exited.returncode = 0
                host._runners[runner_id] = _RunnerHandle(
                    exited, tmp_path / "exited.log", session_id=root, stop_evidence=True
                )
                await host._watch_runner(runner_id)
                now[0] = 3601
                assert tracking.status(root, runner_id) == "unknown"
                assert tracking.has_confirmed_exit(root, runner_id)
                busy = Mock(spec=subprocess.Popen)
                busy.pid = 12345
                busy.poll.return_value = None
                busy.wait.return_value = 0

                def hold_stop():
                    busy_entered.set()
                    assert busy_released.wait(timeout=10)

                busy.terminate.side_effect = hold_stop
                host._spawn_superseded_stop(
                    "c" * 32,
                    _RunnerHandle(busy, tmp_path / "busy.log", session_id="d" * 32),
                    "d" * 32,
                )
                busy_task = next(iter(host._runner_stop_tasks))
                assert await asyncio.to_thread(busy_entered.wait, 5)
                assert (
                    await host._session_stop_status("d" * 32, "c" * 32) == "teardown_in_progress"
                )
            elif state == "pending_generation":
                spawn = asyncio.get_running_loop().create_future()
                busy_task = asyncio.create_task(
                    host._stop_abandoned_spawn(spawn, root, runner_id, stop_evidence=True)
                )
                host._retain_runner_stop(runner_id, busy_task)
            if state in {"oversized_family", "oversized_runner"}:
                from omnigent.server.project_cleanup_walks import CLEANUP_WALK_MEMBER_CAP

                for _ in range(CLEANUP_WALK_MEMBER_CAP + (state == "oversized_family")):
                    store.create_conversation(
                        agent_id=AGENT_ID,
                        parent_conversation_id=root if state == "oversized_family" else None,
                        runner_id=runner_id if state == "oversized_runner" else None,
                    )
                response = await client.post(
                    f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                )
                assert response.status_code == 409, response.text
                assert response.json()["error"]["cleanup_code"] == "cleanup_collection_too_large"
                assert response.json()["error"]["retryable"] is False
                current = store.get_conversation(root)
                assert current is not None and not current.archived
                assert current.project_id == project and current.runner_id == runner_id
                assert tracking.status(root, runner_id) == "running"
                assert not sent
                return
            if state == "expired_sharer_archive":
                assert app.state.factory.enabled_for(ALICE)
                assert not app.state.factory.enabled_for(BOB)
                ordinary_archive = True
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    assert await orchestration._archive_stop(
                        root,
                        store,
                        app.state.runner_router,
                        app.state.host_registry,
                        cleanup_factory=app.state.factory,
                        cleanup_caller_id=BOB,
                    )
                ordinary_archive = False
                assert len(statements) == 11, statements
                assert not any("from projects" in sql.lower() for sql in statements)
                archived = store.get_conversation(root)
                assert archived is not None and _STOP_RECEIPT_LABEL not in archived.labels
                now[0] = 3601
                assert tracking.status(root, runner_id) == "unknown"
                sent.clear()
            if state in {
                "normal_exit",
                "generation_mismatch",
                "generation_changed",
                "generation_changed_before_detach",
            }:
                tracking.completed(root, runner_id)
            elif state == "unknown":
                tracking = SessionStopTracking()
            elif state == "host_restarted":
                previous_tracking = tracking
                tracking = SessionStopTracking(timer=lambda: now[0])
                host._session_stops = tracking
                assert previous_tracking.status(root, runner_id) == "running"
            elif state in lock_states:
                lock_path = runner_lifetime_lock_path(process_log_dir("runner"), runner_id)
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                lock_process = processes.enter_context(
                    runner_lifetime_process(
                        process_log_dir("runner"),
                        runner_id,
                        bootstrap=lock_bootstrap,
                    )
                )
                if state == "host_restarted_replaced_lock":
                    lock_path.unlink()
                    lock_path.touch()
                if state in {"host_restarted_exited", "host_restarted_lost_reply"}:
                    lock_process.kill()
                    lock_process.wait(timeout=5)
                tracking = SessionStopTracking(timer=lambda: now[0])
                host._session_stops = tracking
            elif state == "upgrade":
                connection.hello.capabilities = []
            elif state == "non_owner":
                connection.host_id = "e" * 32
            elif state in {"missing_runner", "cleared_runner"}:
                from omnigent.entities import MessageData, NewConversationItem

                history = store.append(
                    root,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="saved-response",
                            data=MessageData(
                                role="user",
                                content=[{"type": "input_text", "text": "Keep this history"}],
                            ),
                        )
                    ],
                )
                if state == "cleared_runner":
                    cleared = await client.patch(
                        f"/v1/sessions/{root}", json={"runner_id": ""}, headers=AS_ALICE
                    )
                    assert cleared.status_code == 200, cleared.text
                else:
                    # An older server clears the runner without issuing a receipt.
                    store.clear_runner_id(root)
                current = store.get_conversation(root)
                assert current is not None and current.runner_id is None
                assert current.host_id == host_id and current.project_id == project
                assert not current.archived
            if state == "stop_timeout":
                tracking.started(root, runner_id)
                host._runners[runner_id] = _RunnerHandle(
                    process, tmp_path / "runner.log", session_id=root
                )
            url = f"/v1/projects/{project}/sessions:cleanup"
            if state in lock_states and state != "stop_timeout":
                assert await asyncio.wait_for(
                    host._session_stop_status(root, runner_id), timeout=2
                ) == (
                    "stopped"
                    if state in {"host_restarted_exited", "host_restarted_lost_reply"}
                    else "unknown"
                )
            response = await client.post(url, headers=AS_ALICE)
            if state in busy_states:
                assert len(stop_results) == 1
                assert stop_results[0].status == "failed"
                assert stop_results[0].error == f"unknown runner: {runner_id}"
                assert busy_task is not None and not busy_task.done()
                if state == "pending_generation":
                    assert response.status_code == 409, response.text
                    error = response.json()["error"]
                    assert (
                        error["cleanup_code"] == "partly_completed" and error["retryable"] is True
                    )
                    assert store.get_conversation(root).project_id == project
                    assert _STOP_RECEIPT_LABEL not in store.get_conversation(root).labels
                    exited = Mock(spec=subprocess.Popen)
                    exited.pid = 12345
                    exited.poll.return_value = exited.returncode = 0
                    spawn.set_result((exited, tmp_path / "exited.log"))
                    await asyncio.wait_for(busy_task, timeout=5)
                    response = await client.post(url, headers=AS_ALICE)
                assert response.status_code == 200 and response.json()["remaining"] is False, (
                    response.text
                )
                kept = store.get_conversation(root)
                assert kept is not None and kept.archived and kept.project_id is None
                if state == "unrelated_busy_host":
                    assert not busy_task.done()
                    busy_released.set()
                    await asyncio.wait_for(busy_task, timeout=5)
                return
            if state == "cleared_runner":
                assert response.status_code == 200, response.text
                current = store.get_conversation(root)
                assert current.archived and current.project_id is None
                assert current.host_id == host_id and current.runner_id is None
                assert store.list_items(root).data == history
                assert not sent
                return
            if state == "missing_runner":
                assert response.status_code == 409, response.text
                error = response.json()["error"]
                assert error["cleanup_code"] == "runner_generation_missing"
                assert error["message"] == (
                    "Session runner generation is missing; have the session owner archive "
                    "and unfile it in one update, then retry project cleanup."
                )
                assert error["session_id"] == root and error["retryable"] is False
                assert store.list_items(root).data == history
                assert not sent
                monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
                archived = await client.patch(
                    f"/v1/sessions/{root}", json={"archived": True}, headers=AS_ALICE
                )
                assert archived.status_code == 200, archived.text
                await asyncio.gather(*list(orchestration._detached_stop_tasks))
                still_filed = await client.post(url, headers=AS_ALICE)
                assert still_filed.status_code == 409, still_filed.text
                assert still_filed.json()["error"]["cleanup_code"] == "runner_generation_missing"
                unfiled = await client.patch(
                    f"/v1/sessions/{root}",
                    json={"archived": True, "project_id": ""},
                    headers=AS_ALICE,
                )
                assert unfiled.status_code == 200, unfiled.text
                await asyncio.gather(*list(orchestration._detached_stop_tasks))
                cleaned = await client.post(url, headers=AS_ALICE)
                assert cleaned.status_code == 200 and cleaned.json()["remaining"] is False, (
                    cleaned.text
                )
                deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
                assert deleted.status_code == 200 and deleted.json()["deleted"] is True, (
                    deleted.text
                )
                current = store.get_conversation(root)
                assert current is not None and current.archived and current.project_id is None
                assert current.host_id == host_id and current.runner_id is None
                assert store.list_items(root).data == history
                return
            if state in {
                "normal_exit",
                "lost_acknowledgement",
                "expired_sharer_archive",
                "host_restarted_exited",
            }:
                assert response.status_code == 200 and response.json()["remaining"] is False, (
                    response.text
                )
                current = store.get_conversation(root)
                assert current is not None and current.project_id is None
                if state in {"expired_sharer_archive", "host_restarted_exited"}:
                    assert current.labels[_STOP_RECEIPT_LABEL] == _stop_receipt_value(
                        root, host_id, runner_id
                    )
                assert sent.count("host.stop_runner") == (state == "lost_acknowledgement")
                assert sent.count("host.session_stop_status") == 1
            else:
                if state == "stop_timeout":
                    assert process.wait.call_count == 2
                    process.terminate.assert_called_once()
                    process.kill.assert_called_once()
                    assert tracking.status(root, runner_id) == "unknown"
                    assert response.status_code == 409, response.text
                    assert response.json()["error"]["retryable"] is True
                if state == "host_restarted" or state in lock_states:
                    assert response.status_code == 409, response.text
                current = store.get_conversation(root)
                assert current is not None and current.project_id == project
                if state == "host_restarted":
                    error = response.json()["error"]
                    assert error["cleanup_code"] == "runner_exit_evidence_unavailable"
                    assert error["retryable"] is False
                    assert error["session_id"] == root and error["host_id"] == host_id
                    assert error["runner_id"] == runner_id
                    assert error["message"] == (
                        f"Session '{root}' has no confirmed runner exit evidence on "
                        f"host 'local' ({host_id}); have the session owner archive "
                        "and unfile it in one update, then retry project cleanup."
                    )
                    assert _STOP_RECEIPT_LABEL not in current.labels
                    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
                    unfiled = await client.patch(
                        f"/v1/sessions/{root}",
                        json={"archived": True, "project_id": ""},
                        headers=AS_ALICE,
                    )
                    assert unfiled.status_code == 200, unfiled.text
                    await asyncio.gather(*list(orchestration._detached_stop_tasks))
                    cleaned = await client.post(url, headers=AS_ALICE)
                    assert cleaned.status_code == 200 and cleaned.json()["remaining"] is False
                    deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
                    assert deleted.status_code == 200, deleted.text
                    kept = store.get_conversation(root)
                    assert kept is not None and kept.archived and kept.project_id is None
                    assert kept.host_id == host_id and kept.runner_id == runner_id
                    assert _STOP_RECEIPT_LABEL not in kept.labels
                    assert not connection.pending_session_stop_status
                    return
                if state == "upgrade":
                    assert response.status_code == 409
                    assert response.json()["error"]["cleanup_code"] == "host_upgrade_required"
                    assert response.json()["error"]["retryable"] is True
                    assert "Upgrade host 'local'" in response.json()["error"]["message"]
                    assert sent == []
                recovered = True
                connection.host_id = host_id
                connection.hello.capabilities = [CAP_SESSION_STOP_STATUS]
                if state in lock_states:
                    assert _STOP_RECEIPT_LABEL not in current.labels
                    assert lock_process is not None
                    if state not in {"host_restarted_exited", "host_restarted_lost_reply"}:
                        assert lock_process.poll() is None
                        lock_process.kill()
                        lock_process.wait(timeout=5)
                        if state == "host_restarted_replaced_lock":
                            # Replacement evidence is unusable even after the old process exits.
                            assert (
                                await asyncio.wait_for(
                                    host._session_stop_status(root, runner_id), timeout=2
                                )
                                == "unknown"
                            )
                            lock_path.unlink()
                            runner_id = "f" * 32
                            store.replace_runner_id(root, runner_id)
                            replacement = processes.enter_context(
                                runner_lifetime_process(
                                    process_log_dir("runner"),
                                    runner_id,
                                    bootstrap=lock_bootstrap,
                                )
                            )
                            replacement.kill()
                            replacement.wait(timeout=5)
                    tracking = SessionStopTracking(timer=lambda: now[0])
                    host._session_stops = tracking
                else:
                    store.replace_runner_id(root, runner_id)
                    tracking.started(root, runner_id)
                    tracking.completed(root, runner_id)
                response = await client.post(url, headers=AS_ALICE)
                assert response.status_code == 200 and response.json()["remaining"] is False, (
                    response.text
                )
                current = store.get_conversation(root)
                assert current is not None and current.project_id is None
            if state in lock_states:
                assert current.labels[_STOP_RECEIPT_LABEL] == _stop_receipt_value(
                    root, host_id, runner_id
                )
                assert runner_lifetime_lock_path(process_log_dir("runner"), runner_id).exists()
            assert not connection.pending_session_stop_status
    finally:
        busy_released.set()
        if spawn is not None and not spawn.done():
            spawn.cancel()
        if busy_task is not None:
            await asyncio.wait_for(asyncio.gather(busy_task, return_exceptions=True), 10)
        if peer is not None:
            peer.cancel()
            await asyncio.gather(peer, return_exceptions=True)
        try:
            await asyncio.gather(*replies)
        finally:
            processes.close()
            sa.event.remove(engine, "before_cursor_execute", replace_before_detach)
            probe.dispose()
            app.state.factory.close()


@pytest.mark.asyncio
async def test_cleanup_preview_counts_collaborator_activity_across_pages(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes._sessions import common
    from omnigent.stores.host_store import HostStore
    from tests.server.test_factory_access import BOB, _seed_session

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "local", BOB)
    app.state.host_store = hosts
    connection = SimpleNamespace(
        host_id=host_id,
        hello=SimpleNamespace(capabilities=["session_stop_status"]),
        pending_session_stop_status={},
        pending_stops={},
        pending_runner_status={},
    )
    status = "unknown"
    frames: list[str] = []

    def send(conn, text):
        frame = json.loads(text)
        frames.append(frame["kind"])
        if frame["kind"] == "host.session_stop_status":
            conn.pending_session_stop_status[frame["request_id"]].set_result(
                {**frame, "status": status}
            )
        elif frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            conn.pending_stops[frame["request_id"]].set_result({"status": "failed"})

    monkeypatch.setattr(app.state.host_registry, "get", lambda _: connection)
    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    try:
        async with _client(app) as client:
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            store.update_conversation(root, archived=True)
            for _ in range(128):
                idle = store.create_conversation(agent_id=AGENT_ID, project_id=project)
                store.update_conversation(idle.id, archived=True)
            collaborator = _seed_session(db_uri, BOB)
            assert store.set_conversation_project(collaborator, project)
            store.set_host_id(collaborator, host_id, workspace="/tmp/demo")
            store.set_runner_id(collaborator, runner_id)
            store.update_conversation(collaborator, archived=True)
            assert collaborator not in common._session_status_cache
            # DELETE supplies the one confirmation; archived unknown work still counts.
            preview = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
            assert preview.status_code == 409
            assert preview.json()["error"]["cleanup_code"] == "members_remaining"
            assert preview.json()["error"]["remaining_members"] == 130
            assert frames == []
            cleanup = f"/v1/projects/{project}/sessions:cleanup"
            await client.post(cleanup, headers=AS_ALICE)
            current = store.get_conversation(collaborator)
            assert current is not None and current.project_id == project
            status = "stopped"
            # The 130 members fit in two passes at the request's 100-member cap.
            for _ in range(2):
                response = await client.post(cleanup, headers=AS_ALICE)
                assert response.status_code == 200, response.text
                if not response.json()["remaining"]:
                    break
                assert response.json()["progressed"] is True
            assert response.json()["remaining"] is False, response.text
            current = store.get_conversation(collaborator)
            assert current is not None and current.project_id is None
            deleted = await client.delete(f"/v1/projects/{project}", headers=AS_ALICE)
            assert deleted.status_code == 200

            # Missing-history members count too, without scanning the whole range.
            import uuid

            from omnigent.db.db_models import SqlConversationMetadata
            from omnigent.stores.conversation_store import PROJECT_MEMBER_COUNT_CAP
            from tests._helpers.statements import recorded_statements

            _, large_project = await _seed(db_uri, client, opted_in=True, level=None)
            with store._engine.begin() as db:
                db.execute(
                    sa.insert(SqlConversationMetadata),
                    [
                        {"id": uuid.uuid4().hex, "project_id": large_project}
                        for _ in range(PROJECT_MEMBER_COUNT_CAP + 4)
                    ],
                )
            frames.clear()
            with recorded_statements(db_uri) as statements:
                refusal = await client.delete(f"/v1/projects/{large_project}", headers=AS_ALICE)
            assert refusal.status_code == 409
            fields = refusal.json()["error"]
            assert fields["remaining_members"] == PROJECT_MEMBER_COUNT_CAP + 1
            assert fields["remaining_members_truncated"] is True
            counts = [
                sql
                for sql in statements
                if "count(" in sql.lower() and "omnigent_conversation_metadata" in sql
            ]
            assert counts and all("limit" in sql.lower() for sql in counts)
            assert not frames
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["walk", "retained_stop", "retained_stop_missing", "own_stop"])
async def test_cleanup_concurrent_descendants_stop_before_detachment(
    runtime_init: None, db_uri: str, tmp_path: Path, race: str
) -> None:
    from unittest.mock import AsyncMock

    import httpx

    from omnigent.db import current_query_name
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
    from omnigent.runtime import get_runner_client, set_runner_client
    from omnigent.stores.host_store import HostStore
    from tests._helpers.async_tasks import format_await_chain
    from tests._helpers.polling import poll_until_async

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    for host_id in ("a" * 32, "d" * 32):
        hosts.upsert_on_connect(host_id, "example", ALICE)
    app.state.host_store = hosts
    root_page = threading.Event()
    child_page = threading.Event()
    release_root = threading.Event()
    release_child = threading.Event()
    archived = threading.Event()
    page_lock = threading.Lock()
    old_stop = asyncio.Event()
    release_old_stop = asyncio.Event()
    new_stop = asyncio.Event()
    release_new_stop = asyncio.Event()
    root = child_id = new_id = ""
    stopped: list[str] = []
    requests: list[asyncio.Task] = []
    previous_client = get_runner_client()
    set_runner_client(None)
    generations = ("b" * 32, "c" * 32)

    async def control(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path.endswith("/events")
        target = request.url.path.split("/")[3]
        if target == child_id and race != "walk" and not old_stop.is_set():
            old_stop.set()
            await release_old_stop.wait()
        if target == new_id:
            new_stop.set()
            await release_new_stop.wait()
        stopped.append(target)
        return httpx.Response(200)

    def interleave_pages(_conn, _cursor, sql, params, *_args):
        operation = current_query_name() or ""
        if operation.endswith("archive_project_member") and sql == "BEGIN IMMEDIATE":
            archived.set()
        if (
            race != "walk"
            or not archived.is_set()
            or not operation.endswith("list_child_conversation_ids_page")
        ):
            return
        gate = None
        with page_lock:
            if (
                any(value in (root, bytes.fromhex(root)) for value in params)
                and not root_page.is_set()
            ):
                root_page.set()
                gate = release_root
            elif (
                any(value in (child_id, bytes.fromhex(child_id)) for value in params)
                and not child_page.is_set()
            ):
                child_page.set()
                gate = release_child
        if gate is not None:
            assert gate.wait(15), "Child-page barrier was not released"

    sa.event.listen(store._engine, "before_cursor_execute", interleave_pages)
    try:
        async with (
            _client(app) as client,
            httpx.AsyncClient(
                transport=httpx.MockTransport(control), base_url="https://runner.example.com"
            ) as runner,
        ):
            for generation in generations:
                app.state.runner_router._clients[generation] = runner
                app.state.tunnel_registry.register(
                    generation,
                    AsyncMock(),
                    HelloFrame(
                        runner_version="test",
                        frame_protocol_version=1,
                        harnesses=["claude-sdk"],
                        envs=["os_sandbox"],
                        capabilities=[],
                    ),
                )
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            if race == "retained_stop_missing":
                from omnigent.db.db_models import SqlConversation

                missing = store.create_conversation(agent_id=AGENT_ID)
                with store._conv_engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlConversation)
                        .where(SqlConversation.id == root)
                        .values(parent_conversation_id=missing.id, root_conversation_id=missing.id)
                    )
                    connection.execute(
                        sa.delete(SqlConversation).where(SqlConversation.id == missing.id)
                    )
                assert store.get_conversation(missing.id) is None
            child = store.create_conversation(
                agent_id=AGENT_ID, parent_conversation_id=root, runner_id=generations[0]
            )
            child_id = child.id
            store.set_host_id(child.id, "a" * 32, workspace="/tmp/example")
            if race == "walk":
                grandchild = store.create_conversation(
                    agent_id=AGENT_ID, parent_conversation_id=child.id, runner_id=generations[1]
                )
                new_id = grandchild.id
                store.set_host_id(new_id, "d" * 32, workspace="/tmp/example")
            url = f"/v1/projects/{project}/sessions:cleanup"
            first = asyncio.create_task(client.post(url, headers=AS_ALICE))
            requests.append(first)
            if race == "walk":
                assert await asyncio.to_thread(root_page.wait, 10)
                second = asyncio.create_task(client.post(url, headers=AS_ALICE))
                requests.append(second)
                assert await asyncio.to_thread(child_page.wait, 10)
                release_root.set()
                completing = first
            else:
                await asyncio.wait_for(old_stop.wait(), 10)
                if race != "own_stop":
                    timed_out = await asyncio.wait_for(first, 35)
                    assert timed_out.status_code == 409, timed_out.text
                else:
                    assert not first.done()
                assert store.get_conversation(root).project_id == project
                added = store.create_conversation(
                    agent_id=AGENT_ID, parent_conversation_id=root, runner_id=generations[1]
                )
                new_id = added.id
                store.set_host_id(new_id, "d" * 32, workspace="/tmp/example")
                if race == "own_stop":
                    completing = first
                else:
                    before_retry = asyncio.all_tasks()
                    completing = asyncio.create_task(client.post(url, headers=AS_ALICE))
                    requests.append(completing)

                    def retry_is_joining() -> bool:
                        for task in asyncio.all_tasks() - before_retry:
                            frames = format_await_chain(task.get_coro())
                            if any(
                                frame.endswith(":_set_session_archived") for frame in frames
                            ) and any(frame.endswith(":wait_for") for frame in frames):
                                return True
                        return False

                    await poll_until_async(retry_is_joining, timeout_s=10, interval_s=0.01)
                assert child_id not in stopped
                release_old_stop.set()
            waiter = asyncio.create_task(new_stop.wait())
            try:
                await asyncio.wait(
                    {completing, waiter}, timeout=10, return_when=asyncio.FIRST_COMPLETED
                )
                assert new_stop.is_set(), "New descendant was omitted from teardown"
                assert store.get_conversation(root).project_id == project
                assert new_id not in stopped
                release_new_stop.set()
                response = await asyncio.wait_for(completing, 10)
                assert response.status_code == 200 and response.json()["remaining"] is False, (
                    response.text
                )
                assert new_id in stopped
                assert store.get_conversation(root).project_id is None
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            release_child.set()
            for response in await asyncio.gather(*requests):
                assert response.status_code in (200, 409), response.text
    finally:
        release_root.set()
        release_child.set()
        release_old_stop.set()
        release_new_stop.set()
        await asyncio.gather(*requests, return_exceptions=True)
        await asyncio.gather(*list(orchestration._detached_stop_tasks), return_exceptions=True)
        sa.event.remove(store._engine, "before_cursor_execute", interleave_pages)
        for generation in generations:
            app.state.runner_router._clients.pop(generation, None)
            app.state.tunnel_registry.deregister(generation, retire=False)
        set_runner_client(previous_client)
        app.state.factory.close()
