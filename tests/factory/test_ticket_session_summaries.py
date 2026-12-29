"""Ticket roster snapshots preserve detail projections without per-card database reads."""

import asyncio
import json
import time
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from starlette.requests import Request

from omnigent.db.utils import get_or_create_engine
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.factory.access import FactoryAccess, FactoryCaller
from omnigent.factory.role_launch import ROLE_CONTINUATION_SOURCE_LABEL_KEY
from omnigent.factory.ticket_card_status import summarize_linked_sessions
from omnigent.runtime import get_runner_client, pending_elicitations, set_runner_client
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from omnigent.server.permissions import project_session_access_scope
from omnigent.server.routes._sessions.orchestration import (
    _SESSION_SUMMARY_CONCURRENCY,
    _runner_status_probe_inflight,
    get_session_summaries,
)
from omnigent.server.routes.sessions.routes_core import session_list_access
from omnigent.server.sharing_settings import (
    SharingMode,
    public_sharing_policy_scope,
)
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store import (
    MAX_STORED_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    STARTUP_LABEL,
)
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.saved_inputs import seed_saved_inputs
from tests._helpers.statements import recorded_statements
from tests.factory.test_ticket_journeys import board as board
from tests.factory.test_ticket_journeys import mock_llm as mock_llm
from tests.factory.test_ticket_journeys import runtime_init as runtime_init
from tests.factory.test_ticket_journeys import server as server
from tests.server.helpers import FakeSandboxLauncher
from tests.server.routes.test_factory_routes import AS_ALICE, AS_BOB, _share
from tests.server.test_project_access_provider import ALICE, BOB, _seed_session

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def isolate_snapshot_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate snapshot state and exercise public grants on an authenticated server."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    monkeypatch.setenv("OMNIGENT_PUBLIC_SHARING_MAX_LEVEL", "edit")
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "server-state"))
    yield
    pending_elicitations.reset_for_tests()


def snapshot_metadata(board: Any, db_uri: str, session_id: str) -> None:
    """Give each linked session host, family, descendant prompt and saved-input overlays."""
    store = board.factory.conversation_store
    host_id = session_id
    board.app.state.host_store.upsert_on_connect(host_id, host_id, ALICE)
    store.set_host_id(session_id, host_id, workspace="/workspace/project")
    sibling = _seed_session(db_uri, ALICE)
    store.set_conversation_project(sibling, board.project)
    store.add_new_sibling(session_id, sibling, user_id=ALICE)
    child = store.create_conversation(
        parent_conversation_id=session_id, agent_id=store.get_conversation(session_id).agent_id
    )
    pending_elicitations.record_root(child.id, session_id)
    pending_elicitations.record_publish(
        child.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "prompt-" + session_id,
            "params": {"message": "Allow?", "mode": "form", "requestedSchema": {"type": "object"}},
        },
    )
    store.set_labels(session_id, {STARTUP_LABEL: "ready"})
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="history",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Before"}]),
            ),
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="failed",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "Failed prompt"}]
                ),
            ),
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "Queued prompt"}]
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="history",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "After"}]),
            ),
        ],
    )


def enable_snapshot_metadata(board: Any, db_uri: str, delivery: bool) -> None:
    """Use real host and saved-input services without starting background workers."""
    store = board.factory.conversation_store
    store.saved_message_delivery_enabled = lambda: delivery
    board.app.state.host_store = HostStore(db_uri)
    board.app.state.sandbox_config = ManagedSandboxDeployment(
        configs=(
            ManagedSandboxConfig(
                server_url="https://server.example.test",
                launcher_factory=FakeSandboxLauncher,
                token_ttl_s=3600,
            ),
        )
    )
    board.app.state.session_inputs = ManagedStartupInputs(store, HostRegistry())


@pytest.mark.parametrize("viewer", [AS_ALICE, AS_BOB])
@pytest.mark.parametrize("delivery", [False, True])
async def test_summaries_match_session_detail(
    board: Any, db_uri: str, viewer: Any, delivery: bool
) -> None:
    """Readable roster snapshots equal the same caller's lightweight detail response."""
    ticket = await board.request("POST", title="Linked work")
    enable_snapshot_metadata(board, db_uri, delivery)
    _share(db_uri, board.project, 1)
    sessions = board.factory.conversation_store
    for index in range(2):
        session_id = _seed_session(db_uri, ALICE)
        sessions.set_conversation_project(session_id, board.project)
        sessions.set_labels(session_id, {"custom-label": str(index), "git_branch": "work"})
        sessions.set_runner_id(session_id, f"summary-runner-{index}")
        sessions.touch_runner_liveness([f"summary-runner-{index}"], int(time.time()))
        snapshot_metadata(board, db_uri, session_id)
        await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")
    roster = await board.request(
        "GET", f"/{ticket['id']}/sessions?names=true&summaries=true", user=viewer
    )
    assert len(roster["data"]) == 2
    for row in roster["data"]:
        detail = await board.client.get(
            f"/v1/sessions/{row['session_id']}?include_items=false&include_usage=false",
            headers=viewer,
        )
        assert detail.status_code == 200, detail.text
        assert row["session"] == detail.json()
        assert row["session"]["labels"]["custom-label"] in ("0", "1")
        assert row["session"]["usage_included"] is False
        assert row["redacted"] is False


async def test_summaries_redact_unreadable_session(board: Any, db_uri: str) -> None:
    """An unreadable link retains its unavailable identity and has a null snapshot."""
    ticket = await board.request("POST", title="Private linked work")
    session_id = _seed_session(db_uri, BOB)
    board.factory.conversation_store.set_conversation_project(session_id, board.project)
    link = await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")
    board.app.state.factory_sharing_mode = lambda: SharingMode.OFF
    page = await board.request("GET", f"/{ticket['id']}/sessions?names=true&summaries=true")
    assert page["data"][0] == {
        **link,
        "name": None,
        "identity_id": None,
        "redacted": True,
        "session": None,
    }
    detail = await board.client.get(f"/v1/sessions/{session_id}", headers=AS_ALICE)
    assert detail.status_code == 404


async def test_legacy_roster_bytes_are_unchanged(board: Any, db_uri: str) -> None:
    """Absent summaries preserve both legacy response bodies, including their field order."""
    ticket = await board.request("POST", title="Legacy linked work")
    session_id = _seed_session(db_uri, ALICE)
    board.factory.conversation_store.set_conversation_project(session_id, board.project)
    base = await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")
    for query, row in (
        ("", base),
        ("?summaries=true", base),
        ("?names=true", {**base, "name": "test-agent", "identity_id": None, "redacted": False}),
        (
            "?names=true&summaries=false",
            {**base, "name": "test-agent", "identity_id": None, "redacted": False},
        ),
    ):
        response = await board.client.get(
            board.path + f"/{ticket['id']}/sessions" + query, headers=AS_ALICE
        )
        assert response.status_code == 200
        assert (
            response.content
            == json.dumps(
                {"object": "list", "data": [row], "next_cursor": None}, separators=(",", ":")
            ).encode()
        )


@pytest.mark.parametrize("metadata", [None, False, True])
async def test_summary_roster_sql_is_bounded(
    board: Any, db_uri: str, metadata: bool | None
) -> None:
    """A ten-session roster uses the same bounded SQL budget as a two-session roster."""
    ticket = await board.request("POST", title="Roster query budget")
    if metadata is not None:
        enable_snapshot_metadata(board, db_uri, metadata)
    counts = []
    for count in (2, 10):
        for _ in range(count - (2 if counts else 0)):
            session_id = _seed_session(db_uri, ALICE)
            board.factory.conversation_store.set_conversation_project(session_id, board.project)
            await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")
            if metadata is not None:
                snapshot_metadata(board, db_uri, session_id)
        with recorded_statements(db_uri, own_work_only=True) as statements:
            page = await board.request(
                "GET", f"/{ticket['id']}/sessions?names=true&summaries=true"
            )
        assert len(page["data"]) == count
        assert all(row["session"] is not None for row in page["data"])
        counts.append(len(statements))
    assert counts[1] == counts[0], counts
    assert counts[1] <= 100, counts


async def test_summary_roster_caps_concurrent_runner_probes(board: Any, db_uri: str) -> None:
    """A hundred snapshots keep actual in-flight runner HTTP requests within the build cap."""
    ticket = await board.request("POST", title="Bounded roster work")
    session_ids = set()
    for _ in range(100):
        session_id = _seed_session(db_uri, ALICE)
        session_ids.add(session_id)
        board.factory.conversation_store.set_conversation_project(session_id, board.project)
        await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")

    active = 0
    peak = 0
    observed = set()

    async def runner(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal active, peak
        timer = None
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            observed.add(headers.split(b" ")[1].decode().rsplit("/", 1)[1])
            active += 1
            peak = max(peak, active)
            # Hold the external response to expose overlap, without asserting elapsed time.
            release = asyncio.Event()
            timer = asyncio.get_running_loop().call_later(0.05, release.set)
            await release.wait()
            body = b'{"status":"running"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            if timer is not None:
                timer.cancel()
                active -= 1
            writer.close()
            await writer.wait_closed()

    previous = get_runner_client()
    async with await asyncio.start_server(runner, "127.0.0.1", 0, backlog=256) as listener:
        port = listener.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=0),
            trust_env=False,
        ) as client:
            set_runner_client(client)
            try:
                page = await board.request(
                    "GET", f"/{ticket['id']}/sessions?names=true&summaries=true&limit=100"
                )
            finally:
                set_runner_client(previous)
    assert len(page["data"]) == 100
    assert all(row["session"]["status"] == "running" for row in page["data"])
    assert observed == session_ids
    assert 1 < peak <= _SESSION_SUMMARY_CONCURRENCY


@pytest.mark.parametrize(
    ("grant", "policies"),
    [
        pytest.param(grant, (policy,), id=f"{grant}-policy-{'on' if policy else 'off'}")
        for grant in ("owner", "edit", "read", "public", "project-role", "admin")
        for policy in (False, True)
    ]
    + [pytest.param("read-and-public-edit", (True, False), id="read-and-public-edit")],
)
async def test_summary_access_fields_match_detail(
    board: Any, db_uri: str, policies: tuple[bool, ...], grant: str
) -> None:
    """Roster access fields match the detail endpoint across grants and live policy states."""
    ticket = await board.request("POST", title="Access parity")
    _share(db_uri, board.project, LEVEL_EDIT if grant == "project-role" else LEVEL_READ)
    store = board.factory.conversation_store
    permissions = board.app.state.permission_store
    session_id = _seed_session(db_uri, BOB if grant == "owner" else ALICE)
    store.set_conversation_project(session_id, board.project)
    await board.request("PUT", f"/{ticket['id']}/sessions/{session_id}")
    store.set_labels(session_id, {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"})
    if grant in ("read", "edit"):
        permissions.grant(BOB, session_id, LEVEL_READ if grant == "read" else LEVEL_EDIT)
    elif grant == "public":
        permissions.ensure_user(RESERVED_USER_PUBLIC)
        permissions.grant(RESERVED_USER_PUBLIC, session_id, LEVEL_READ)
    elif grant == "read-and-public-edit":
        permissions.grant(BOB, session_id, LEVEL_READ)
        permissions.ensure_user(RESERVED_USER_PUBLIC)
        permissions.grant(RESERVED_USER_PUBLIC, session_id, LEVEL_EDIT)
    elif grant == "admin":
        permissions.set_admin(BOB, True)
        assert permissions.is_admin(BOB)
    for policy in policies:
        board.app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "factory" if policy else ""}
        )
        if policy:
            page = await board.request(
                "GET", f"/{ticket['id']}/sessions?names=true&summaries=true", user=AS_BOB
            )
        else:
            # With Factory off, exercise the real enrichment below the HTTP gate.
            project = SqlAlchemyProjectStore(db_uri).get(board.project, user_id=ALICE)
            assert project is not None
            request = Request({"type": "http", "app": board.app, "headers": []})
            access = FactoryAccess(
                auth_provider=UnifiedAuthProvider(source="header"),
                conversation_store=store,
                permission_store=permissions,
                session_access=partial(
                    session_list_access, permission_store=permissions, conversation_store=store
                ),
                session_summaries=partial(
                    get_session_summaries,
                    conversation_store=store,
                    agent_store=board.factory.agent_store,
                    agent_cache=board.factory.agent_cache,
                    liveness_lookup=None,
                    runner_exit_reports=None,
                ),
            )
            with (
                project_session_access_scope(board.factory),
                public_sharing_policy_scope(board.app.state.public_sharing_max_level),
            ):
                page = await summarize_linked_sessions(
                    request,
                    board.factory,
                    FactoryCaller(BOB, project, LEVEL_READ),
                    access,
                    {
                        "data": [{"session_id": session_id, "involvement": None}],
                        "next_cursor": None,
                    },
                )
        detail = await board.client.get(
            f"/v1/sessions/{session_id}?include_items=false&include_usage=false", headers=AS_BOB
        )
        row = page["data"][0]
        if not policy and grant == "project-role":
            assert detail.status_code == 404
            assert row["redacted"] is True and row["session"] is None
            return
        assert detail.status_code == 200, detail.text
        wire = detail.json()
        if grant in ("owner", "admin"):
            assert wire["permission_level"] == LEVEL_OWNER
        if grant == "read-and-public-edit":
            assert wire["permission_level"] == (LEVEL_READ if policy else LEVEL_EDIT)
        assert row["redacted"] is False
        assert (
            row["session"]["side_chat_allowed"] == wire["side_chat_allowed"] == (grant == "owner")
        )
        for key in wire:
            if "permission" in key or "level" in key or key == "labels":
                assert row["session"][key] == wire[key], key
        assert row["session"]["labels"][ROLE_CONTINUATION_SOURCE_LABEL_KEY] == session_id


async def test_session_list_preserves_user_first_level_for_mixed_grants(
    board: Any, db_uri: str
) -> None:
    """The session list intentionally keeps main's user-first level for mixed grants."""
    session_id = _seed_session(db_uri, ALICE)
    board.factory.conversation_store.set_conversation_project(session_id, board.project)
    permissions = board.app.state.permission_store
    permissions.grant(BOB, session_id, LEVEL_READ)
    permissions.ensure_user(RESERVED_USER_PUBLIC)
    permissions.grant(RESERVED_USER_PUBLIC, session_id, LEVEL_EDIT)
    board.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    listed = await board.client.get("/v1/sessions", headers=AS_BOB)
    assert listed.status_code == 200, listed.text
    row = next(row for row in listed.json()["data"] if row["id"] == session_id)
    assert row["permission_level"] == LEVEL_READ
    detail = await board.client.get(
        f"/v1/sessions/{session_id}?include_items=false&include_usage=false", headers=AS_BOB
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["permission_level"] == LEVEL_EDIT


@pytest.mark.parametrize("failure", ["overflow-bounded", "overflow-delivery", "missing-agent"])
async def test_summary_session_failure_keeps_healthy_neighbor(
    board: Any, db_uri: str, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken session keeps its own detail error without taking healthy roster cards with it."""
    ticket = await board.request("POST", title="Partial roster")
    store = board.factory.conversation_store
    healthy = _seed_session(db_uri, ALICE)
    if failure == "missing-agent":
        broken = store.create_conversation(project_id=board.project).id
        board.app.state.permission_store.grant(ALICE, broken, LEVEL_OWNER)
    else:
        broken = _seed_session(db_uri, ALICE)
    for sid in (healthy, broken):
        store.set_conversation_project(sid, board.project)
        await board.request("PUT", f"/{ticket['id']}/sessions/{sid}")
    if failure.startswith("overflow"):
        enable_snapshot_metadata(board, db_uri, failure == "overflow-delivery")
        board.app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "factory,bounded_store_reads"}
        )
        saved = NewConversationItem(
            type="message",
            response_id=PENDING_INPUT_RESPONSE_ID,
            status="failed",
            data=MessageData(role="user", content=[{"type": "input_text", "text": "Saved input"}]),
        )
        for sid, count in ((healthy, 1), (broken, MAX_STORED_PENDING_INPUTS + 1)):
            store.set_labels(sid, {STARTUP_LABEL: "ready"})
            seed_saved_inputs(store, sid, [saved] * count)
    page = await board.request("GET", f"/{ticket['id']}/sessions?names=true&summaries=true")
    rows = {row["session_id"]: row for row in page["data"]}
    assert rows[broken]["session"] is None and rows[broken]["redacted"] is False
    detail = await board.client.get(
        f"/v1/sessions/{healthy}?include_items=false&include_usage=false", headers=AS_ALICE
    )
    assert detail.status_code == 200, detail.text
    assert rows[healthy]["session"] == detail.json()
    diagnostic = (
        "Could not read saved inputs (OmnigentError)"
        if failure.startswith("overflow")
        else "Could not build session summary (OmnigentError)"
    )
    entries = [record for record in caplog.records if record.getMessage() == diagnostic]
    assert [record.getMessage() for record in entries] == [diagnostic]
    assert entries[0].exc_info is None
    refused = await board.client.get(
        f"/v1/sessions/{broken}?include_items=false&include_usage=false", headers=AS_ALICE
    )
    assert refused.status_code == (409 if failure.startswith("overflow") else 500)


@pytest.mark.parametrize("source", ["metadata", "saved-inputs"])
@pytest.mark.parametrize("error", [RuntimeError, TimeoutError], ids=["error", "timeout"])
async def test_summary_batch_failure_leaves_readable_fallbacks(
    board: Any,
    db_uri: str,
    source: str,
    error: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shared read failures retain a successful named roster and type-only diagnostics."""
    ticket = await board.request("POST", title="Available roster")
    store = board.factory.conversation_store
    enable_snapshot_metadata(board, db_uri, False)
    for _ in range(2):
        sid = _seed_session(db_uri, ALICE)
        store.set_conversation_project(sid, board.project)
        store.set_labels(sid, {STARTUP_LABEL: "ready"})
        await board.request("PUT", f"/{ticket['id']}/sessions/{sid}")
    engine = get_or_create_engine(db_uri)

    def fail_read(_connection, _cursor, statement, _parameters, _context, _many):
        target = (
            "agents.bundle_location" in statement
            if source == "metadata"
            else "UNION ALL" in statement and "FROM conversation_items" in statement
        )
        if target:
            raise error("Private storage diagnostic")

    sa.event.listen(engine, "before_cursor_execute", fail_read)
    try:
        page = await board.request("GET", f"/{ticket['id']}/sessions?names=true&summaries=true")
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_read)
    assert len(page["data"]) == 2
    assert all(row["session"] is None and row["redacted"] is False for row in page["data"])
    diagnostic = f"Could not build session summaries ({error.__name__})"
    assert [record.getMessage() for record in caplog.records] == [diagnostic]
    assert caplog.records[0].exc_info is None
    for row in page["data"]:
        detail = await board.client.get(
            f"/v1/sessions/{row['session_id']}?include_items=false&include_usage=false",
            headers=AS_ALICE,
        )
        assert detail.status_code == 200, detail.text


async def test_summary_deadline_keeps_completed_rows_and_detail_fallback(
    board: Any, db_uri: str
) -> None:
    """An unanswered runner cannot hold completed summaries or the card's later detail state."""
    ticket = await board.request("POST", title="Responsive roster")
    store = board.factory.conversation_store
    ids = []
    for _ in range(10):
        sid = _seed_session(db_uri, ALICE)
        ids.append(sid)
        store.set_conversation_project(sid, board.project)
        await board.request("PUT", f"/{ticket['id']}/sessions/{sid}")
    stuck = ids[0]
    release = asyncio.Event()
    entered = asyncio.Event()

    async def runner(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            sid = headers.split(b" ")[1].decode().rsplit("/", 1)[1]
            if sid == stuck:
                entered.set()
                await release.wait()
                return
            body = b'{"status":"running"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    previous = get_runner_client()
    async with await asyncio.start_server(runner, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False
        ) as client:
            set_runner_client(client)
            try:
                # Leave room for mandatory roster reads beyond the two-second enrichment budget.
                page = await asyncio.wait_for(
                    board.request("GET", f"/{ticket['id']}/sessions?names=true&summaries=true"),
                    timeout=3.0,
                )
                assert entered.is_set()
                rows = {row["session_id"]: row for row in page["data"]}
                assert rows[stuck]["session"] is None and rows[stuck]["redacted"] is False
                assert all(rows[sid]["session"]["status"] == "running" for sid in ids[1:])
                # A durable relay update can arrive while the runner's HTTP status is still stuck.
                store.set_session_live_status(stuck, "failed")
                detail = await asyncio.wait_for(
                    board.client.get(
                        f"/v1/sessions/{stuck}?include_items=false&include_usage=false",
                        headers=AS_ALICE,
                    ),
                    timeout=1.0,
                )
                assert detail.status_code == 200, detail.text
                assert detail.json()["status"] == "failed"
                assert not release.is_set()
            finally:
                release.set()
                probe = _runner_status_probe_inflight.get(stuck)
                if probe is not None:
                    await asyncio.wait_for(asyncio.shield(probe), timeout=1.0)
                set_runner_client(previous)
