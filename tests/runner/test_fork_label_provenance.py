"""Regression tests for SEC-42537.

Covers omnigent.fork.* label reservation and runner fork provenance verification.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import ErrorCode, ErrorImpact, OmnigentError
from omnigent.harnesses.claude_native.main import (
    _claude_project_dir_for_cwd,
    _clone_claude_transcript,
    _sanitize_claude_project_name,
)
from omnigent.harnesses.hermes_native.forwarder import _ForwardState
from omnigent.runner.native.orchestration import (
    _claude_fork_source_workspace,
    _hermes_resume_forward_state,
    _hermes_session_max_message_id,
    _read_hermes_session_max_message_id,
    _verify_fork_provenance,
)
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed
from omnigent.server.routes.sessions import routes_resources
from omnigent.session_import.models import (
    IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY,
    IMPORT_SOURCE_LABEL_KEY,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import (
    FORK_CARRY_HISTORY_LABEL_KEY,
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


def test_reject_server_reserved_label_seed_blocks_fork_labels_on_update() -> None:
    for key in (
        FORK_SOURCE_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_CARRY_HISTORY_LABEL_KEY,
        "omnigent.fork",
        "omnigent.fork.custom",
    ):
        try:
            _reject_server_reserved_label_seed({key: "val"})
        except OmnigentError as exc:
            assert exc.code == ErrorCode.INVALID_INPUT
            assert "omnigent.fork.*" in str(exc)
        else:
            raise AssertionError(f"Expected OmnigentError for {key!r} on update")


def test_reject_server_reserved_label_seed_drops_fork_labels_at_creation() -> None:
    # Native /clear copies a fork's labels into the replacement's create, and
    # `omnigent session import` sends carry_history: both must still be accepted.
    for seeds_initial_items in (False, True):
        labels = {
            FORK_SOURCE_LABEL_KEY: "victim-session",
            FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY: "victim-external-id",
            FORK_CARRY_HISTORY_LABEL_KEY: "true",
            "omnigent.fork": "x",
            "omnigent.fork.custom": "x",
            "user.label": "kept",
        }
        _reject_server_reserved_label_seed(
            labels, at_creation=True, seeds_initial_items=seeds_initial_items
        )
        expected = {"user.label": "kept"}
        if seeds_initial_items:
            expected[FORK_CARRY_HISTORY_LABEL_KEY] = "true"
        assert labels == expected, (seeds_initial_items, labels)


def test_verify_fork_provenance_enforces_server_match_and_fails_closed() -> None:
    # Matching source session returns (True, workspace).
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {
        "id": "conv_src",
        "external_session_id": "11111111-1111-1111-1111-111111111111",
        "workspace": "/tmp/src-ws",
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=ok_resp)
    ok, ws = asyncio.run(
        _verify_fork_provenance(
            client,
            session_id="conv_clone",
            fork_source_id="conv_src",
            fork_source_external_id="11111111-1111-1111-1111-111111111111",
        )
    )
    assert ok is True
    assert ws == "/tmp/src-ws"

    # Mismatched external_session_id fails closed.
    ok_mismatch, ws_mismatch = asyncio.run(
        _verify_fork_provenance(
            client,
            session_id="conv_clone",
            fork_source_id="conv_src",
            fork_source_external_id="22222222-2222-2222-2222-222222222222",
        )
    )
    assert ok_mismatch is False
    assert ws_mismatch is None

    # Missing fork_source_id fails closed.
    ok_missing, _ = asyncio.run(
        _verify_fork_provenance(
            client,
            session_id="conv_clone",
            fork_source_id=None,
            fork_source_external_id="11111111-1111-1111-1111-111111111111",
        )
    )
    assert ok_missing is False

    # HTTP 404 from server fails closed.
    not_found = MagicMock(status_code=404)
    client.get = AsyncMock(return_value=not_found)
    ok_404, _ = asyncio.run(
        _verify_fork_provenance(
            client,
            session_id="conv_clone",
            fork_source_id="conv_private",
            fork_source_external_id="11111111-1111-1111-1111-111111111111",
        )
    )
    assert ok_404 is False


def test_clone_claude_transcript_scopes_lookup_to_source_workspace(tmp_path: Path) -> None:
    claude_cfg = tmp_path / "claude_cfg"
    private_ws = tmp_path / "private_repo"
    shared_ws = tmp_path / "shared_repo"
    clone_ws = tmp_path / "clone_repo"
    for d in (private_ws, shared_ws, clone_ws):
        d.mkdir(parents=True)

    src_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    dst_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_cfg)}):
        private_proj = _claude_project_dir_for_cwd(private_ws)
        private_proj.mkdir(parents=True)
        (private_proj / f"{src_id}.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": src_id,
                    "cwd": str(private_ws),
                    "message": {"role": "user", "content": "secret"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Scoped to shared_ws: must NOT discover or clone the transcript in private_ws.
        denied = _clone_claude_transcript(
            source_external_session_id=src_id,
            target_external_session_id=dst_id,
            clone_workspace=clone_ws,
            source_workspace=shared_ws,
        )
        assert denied is None

        # Scoped to private_ws (the verified source workspace): succeeds.
        allowed = _clone_claude_transcript(
            source_external_session_id=src_id,
            target_external_session_id=dst_id,
            clone_workspace=clone_ws,
            source_workspace=private_ws,
        )
        assert allowed is not None
        assert allowed.is_file()


def test_verify_fork_provenance_fails_closed_without_server_client_or_on_an_import_bound_id() -> (
    None
):
    src_ext = "11111111-1111-1111-1111-111111111111"
    ok, ws = asyncio.run(
        _verify_fork_provenance(
            None,
            session_id="conv_clone",
            fork_source_id="conv_src",
            fork_source_external_id=src_ext,
        )
    )
    assert (ok, ws) == (False, None)

    def verify(labels: dict[str, str]) -> tuple[bool, str | None]:
        source = MagicMock(status_code=200)
        source.json.return_value = {
            "id": "conv_src",
            "external_session_id": src_ext,
            "workspace": "/tmp/src-ws",
            "labels": labels,
        }
        client = MagicMock()
        client.get = AsyncMock(return_value=source)
        return asyncio.run(
            _verify_fork_provenance(
                client,
                session_id="conv_clone",
                fork_source_id="conv_src",
                fork_source_external_id=src_ext,
            )
        )

    # /v1/imports binds the id the client supplied, and that binding is write-once.
    assert verify(
        {IMPORT_SOURCE_LABEL_KEY: "claude", IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY: src_ext}
    ) == (False, None)
    # An import of an export file has no binding until its first native launch records one.
    assert verify({IMPORT_SOURCE_LABEL_KEY: "claude"}) == (True, "/tmp/src-ws")


def test_verify_fork_provenance_retries_transient_source_failures() -> None:
    src_ext = "11111111-1111-1111-1111-111111111111"
    unavailable = MagicMock(status_code=503)
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"external_session_id": src_ext, "workspace": "/tmp/src-ws"}
    client = MagicMock()
    client.get = AsyncMock(side_effect=[unavailable, ok_resp])
    with patch("omnigent.runner.native.orchestration.asyncio.sleep", new=AsyncMock()):
        ok, ws = asyncio.run(
            _verify_fork_provenance(
                client,
                session_id="conv_clone",
                fork_source_id="conv_src",
                fork_source_external_id=src_ext,
            )
        )
    assert (ok, ws) == (True, "/tmp/src-ws")
    assert client.get.await_count == 2


def test_hermes_relaunch_resumes_only_a_session_in_this_store_and_seeds_the_cursor(
    tmp_path: Path,
) -> None:
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    con.execute(
        "CREATE TABLE messages "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, content TEXT)"
    )
    # Both sessions started long before any relaunch, so discovery would bind neither.
    con.execute("INSERT INTO sessions VALUES ('fork-clone', 1.0)")
    con.execute("INSERT INTO sessions VALUES ('empty', 1.0)")
    for session_id in ("fork-clone", "other", "fork-clone"):
        con.execute("INSERT INTO messages (session_id, content) VALUES (?, 'm')", (session_id,))
    con.commit()
    con.close()

    assert _hermes_session_max_message_id(db, "fork-clone") == 3
    assert _hermes_session_max_message_id(db, "empty") == 0
    # Not in this store (for example a wiped temp dir): the launch must not pass --resume.
    assert _hermes_session_max_message_id(db, "missing") is None
    assert _hermes_session_max_message_id(tmp_path / "absent.db", "fork-clone") is None

    # No usable prior cursor: start past the rows Omnigent already has.
    seeded = _hermes_resume_forward_state(_ForwardState(), "fork-clone", 3, 100.0)
    assert (seeded.hermes_session_id, seeded.last_id, seeded.launch_epoch_s) == (
        "fork-clone",
        3,
        100.0,
    )
    stale = _ForwardState(
        hermes_session_id="other", last_id=9, partial_row_id=9, partial_row_items=1
    )
    seeded = _hermes_resume_forward_state(stale, "fork-clone", 3, 100.0)
    assert (seeded.last_id, seeded.partial_row_id, seeded.partial_row_items) == (3, 0, 0)

    # A prior cursor on the same session is kept, so rows 2 and 3 are still mirrored.
    prior = _ForwardState(
        hermes_session_id="fork-clone", last_id=1, partial_row_id=2, partial_row_items=1
    )
    seeded = _hermes_resume_forward_state(prior, "fork-clone", 3, 100.0)
    assert (seeded.last_id, seeded.partial_row_id, seeded.partial_row_items) == (1, 2, 1)
    assert seeded.launch_epoch_s == 100.0


def test_read_hermes_session_max_message_id_retries_a_transient_error(tmp_path: Path) -> None:
    # A locked store is not a missing session: the read is retried and its result used.
    with (
        patch(
            "omnigent.runner.native.orchestration._hermes_session_max_message_id",
            side_effect=[sqlite3.OperationalError("database is locked"), 7],
        ) as read,
        patch("omnigent.runner.native.orchestration.time.sleep"),
    ):
        assert _read_hermes_session_max_message_id(tmp_path / "state.db", "fork-clone") == 7
    assert read.call_count == 2


def test_read_hermes_session_max_message_id_blocks_when_the_store_stays_unreadable(
    tmp_path: Path,
) -> None:
    # Relaunching without --resume here would start the fork fresh for good, so a
    # store that stays unreadable refuses the relaunch instead of returning "missing".
    with (
        patch(
            "omnigent.runner.native.orchestration._hermes_session_max_message_id",
            side_effect=sqlite3.OperationalError("database is locked"),
        ) as read,
        patch("omnigent.runner.native.orchestration.time.sleep"),
    ):
        try:
            _read_hermes_session_max_message_id(tmp_path / "state.db", "fork-clone")
        except OmnigentError as exc:
            assert exc.impact == ErrorImpact.BLOCKING
        else:
            raise AssertionError("expected a blocking error for a store that stays locked")
    assert read.call_count == 3

    # The same outcome for a real, unreadable file rather than a mocked error.
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database" * 200)
    with patch("omnigent.runner.native.orchestration.time.sleep"):
        try:
            _read_hermes_session_max_message_id(corrupt, "fork-clone")
        except OmnigentError:
            pass
        else:
            raise AssertionError("expected a blocking error for a corrupt store")


def test_read_hermes_session_max_message_id_reports_missing_store_and_session_as_none(
    tmp_path: Path,
) -> None:
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    con.execute(
        "CREATE TABLE messages "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, content TEXT)"
    )
    con.commit()
    con.close()
    assert _read_hermes_session_max_message_id(db, "missing") is None
    assert _read_hermes_session_max_message_id(tmp_path / "absent.db", "missing") is None


def test_verify_fork_provenance_raises_when_transient_failures_persist() -> None:
    # Launching without the clone would record a fresh native session for good, so an
    # outage that outlasts the retries blocks the launch instead of refusing the fork.
    src_ext = "11111111-1111-1111-1111-111111111111"
    for failure in (MagicMock(status_code=503), httpx.ReadTimeout("slow")):
        client = MagicMock()
        if isinstance(failure, Exception):
            client.get = AsyncMock(side_effect=failure)
        else:
            client.get = AsyncMock(return_value=failure)
        with patch("omnigent.runner.native.orchestration.asyncio.sleep", new=AsyncMock()):
            try:
                asyncio.run(
                    _verify_fork_provenance(
                        client,
                        session_id="conv_clone",
                        fork_source_id="conv_src",
                        fork_source_external_id=src_ext,
                    )
                )
            except OmnigentError:
                pass
            else:
                raise AssertionError(f"expected a blocking error for {failure!r}")
        assert client.get.await_count > 1


def test_claude_fork_source_workspace_checks_stored_then_runner_default_only(
    tmp_path: Path,
) -> None:
    src_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    stored_ws = tmp_path / "stored"
    runner_ws = tmp_path / "runner"
    other_ws = tmp_path / "other"
    for d in (stored_ws, runner_ws, other_ws):
        d.mkdir()
    env = {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude_cfg"),
        "OMNIGENT_RUNNER_WORKSPACE": str(runner_ws),
    }
    with patch.dict(os.environ, env):

        def place(ws: Path) -> Path:
            project = _claude_project_dir_for_cwd(ws.resolve())
            project.mkdir(parents=True, exist_ok=True)
            transcript = project / f"{src_id}.jsonl"
            transcript.write_text("{}\n", encoding="utf-8")
            return transcript

        # Only in an unrelated project dir: never found.
        elsewhere = place(other_ws)
        assert _claude_fork_source_workspace(str(stored_ws), src_id) is None
        elsewhere.unlink()

        # A legacy or workspace-less launch wrote it under the runner's default workspace.
        in_runner = place(runner_ws)
        assert _claude_fork_source_workspace(str(stored_ws), src_id) == runner_ws.resolve()
        assert _claude_fork_source_workspace(None, src_id) == runner_ws.resolve()

        # The stored workspace wins when it holds the transcript.
        place(stored_ws)
        assert _claude_fork_source_workspace(str(stored_ws), src_id) == stored_ws.resolve()
        in_runner.unlink()
        assert _claude_fork_source_workspace(str(stored_ws), "../escape") is None


def test_fork_of_unlaunched_fork_drops_the_inherited_native_directive() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SqlAlchemyConversationStore(
            f"sqlite:///{Path(directory) / 'metadata.db'}",
            f"sqlite:///{Path(directory) / 'history.db'}",
        )
        root = store.create_conversation(agent_id="b" * 32, workspace="/repo")
        store.set_external_session_id(root.id, "11111111-1111-1111-1111-111111111111")

        child = store.fork_conversation(root.id)
        assert child.labels.get(FORK_SOURCE_LABEL_KEY) == root.id
        assert (
            child.labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)
            == "11111111-1111-1111-1111-111111111111"
        )

        # The child never launched, so it has no native session of its own; root's id
        # cannot be verified against the child, and resumes past the child's history.
        grandchild = store.fork_conversation(child.id)
        assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in grandchild.labels


def test_claude_fork_source_workspace_skips_an_unresolvable_candidate(tmp_path: Path) -> None:
    src_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    runner_ws = tmp_path / "runner"
    runner_ws.mkdir()
    env = {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude_cfg"),
        "OMNIGENT_RUNNER_WORKSPACE": str(runner_ws),
    }
    with patch.dict(os.environ, env):
        # The unusable stored workspace neither raises nor hides the runner-default one.
        assert _claude_fork_source_workspace(str(loop), src_id) is None
        project = _claude_project_dir_for_cwd(runner_ws.resolve())
        project.mkdir(parents=True)
        (project / f"{src_id}.jsonl").write_text("{}\n", encoding="utf-8")
        assert _claude_fork_source_workspace(str(loop), src_id) == runner_ws.resolve()
    with patch.dict(os.environ, {**env, "OMNIGENT_RUNNER_WORKSPACE": str(loop)}):
        assert _claude_fork_source_workspace(str(loop), src_id) is None


def test_sanitize_claude_project_name_matches_claude_for_long_paths() -> None:
    # Expected names come from Claude Code's own sanitizer (2.1.314).
    assert _sanitize_claude_project_name("/home/me/repo") == "-home-me-repo"
    long_path = "/home/me/" + "x" * 250 + "/repo"
    assert _sanitize_claude_project_name(long_path) == "-home-me-" + "x" * 191 + "-mbo0qz"
    # JavaScript counts UTF-16 units, so a non-BMP character is two dashes.
    assert _sanitize_claude_project_name("/a/\U0001f600b") == "-a---b"
    unicode_path = "/home/me/r\u00e9\u03c0o/" + "abc/" * 60 + "\U0001f600end"
    assert _sanitize_claude_project_name(unicode_path).endswith("-abc-abc-ab-vbe7bb")
    assert len(_sanitize_claude_project_name(unicode_path)) == 207


def test_terminal_transfer_carries_the_predecessors_fork_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = "owner@example.com"
    uri = f"sqlite:///{tmp_path / 'transfer.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    root = conversations.create_conversation(workspace=str(tmp_path))
    fork = conversations.fork_conversation(root.id)
    cleared = conversations.create_conversation(workspace=str(tmp_path))
    other_fork = conversations.fork_conversation(cleared.id)
    plain = conversations.create_conversation(workspace=str(tmp_path))
    plain_target = conversations.create_conversation(workspace=str(tmp_path))
    for session in (fork, cleared, other_fork, plain, plain_target):
        permissions.grant(owner, session.id, LEVEL_OWNER)

    runner = httpx.AsyncClient(
        base_url="http://runner.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"id": "terminal_claude_main"})
        ),
    )

    async def runner_client(session_id: str, *, conversation: object) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", runner_client)
    router = APIRouter()
    routes_resources.register_resources_routes(
        router,
        conversation_store=conversations,
        agent_store=SqlAlchemyAgentStore(uri),
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def omnigent_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": error.message})

    app.include_router(router)

    def transfer(source_id: str, target_id: str) -> None:
        response = client.post(
            f"/sessions/{source_id}/resources/terminals/terminal_claude_main/transfer",
            json={"target_session_id": target_id},
            headers={"X-Forwarded-Email": owner},
        )
        assert response.status_code == 200, response.text

    def fork_source(session_id: str) -> str | None:
        conversation = conversations.get_conversation(session_id)
        assert conversation is not None
        return conversation.labels.get(FORK_SOURCE_LABEL_KEY)

    try:
        with TestClient(app) as client:
            # A /clear replacement of a fork keeps the fork's lineage from its predecessor.
            transfer(fork.id, cleared.id)
            assert fork_source(cleared.id) == root.id
            # A /fork rotation's target keeps the source the server's fork gave it.
            transfer(cleared.id, other_fork.id)
            assert fork_source(other_fork.id) == cleared.id
            # A predecessor that is not a fork gives its replacement no lineage.
            transfer(plain.id, plain_target.id)
            assert fork_source(plain_target.id) is None
    finally:
        asyncio.run(runner.aclose())
