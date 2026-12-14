"""Import error boundary, and import failures that say what went wrong.

A storage failure that isn't an ``OmnigentError`` (a gRPC status, a DB driver
error, an encryption failure) used to escape the per-session handler and the
NDJSON stream generator, so the browser saw the body stop mid-stream ("network
error") and lost the tally. These tests pin the boundary:

- each such failure fails only its session, with a stable code, and the batch
  continues;
- the store's ``classify_import_error`` hook turns a recognized backend error
  into an actionable code and message;
- the stream always ends with ``done`` (``total`` + ``complete``), even after
  an unexpected exception;
- ``/v1/imports`` returns a classified status and body instead of a bare 500,
  for a failed read before the save as for the save itself.

A CLI import naming a host this server never registered is rejected with
``host_not_connected``, and pre-stream rejections carry ``import_code``,
``host_id``, and 422 schema paths on the audit row.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sqlite3
import tempfile
import types
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import BaseModel

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.db.envelope import EnvelopeDecodeError, EnvelopeSizeError
from omnigent.db.utils import clear_engine_cache
from omnigent.errors import ErrorCode, OmnigentError, is_permission_denied_rpc_error
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import app as app_module
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import _host_launch
from omnigent.server.routes import imports as imports_module
from omnigent.session_import.errors import (
    ImportErrorCode,
    LocalImportError,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.import_host_harness import (
    HOST_ID,
    ImportPatchTestCase,
    ImportTestStore,
    TunnelPair,
    client,
    host_record,
    imports_app,
    local_session,
    ndjson,
    patch_local_sessions,
)
from tests.test_errors import _make_rpc_error


class _ResourceExhausted(Exception):
    """Stands in for a backend error the store knows how to classify."""


class _ClassifyingStore(ImportTestStore):
    """A store whose hook recognizes one backend error, like a MySQL-backed store."""

    def __init__(self, uri: str) -> None:
        super().__init__(uri)
        self.classified: list[BaseException] = []

    def classify_import_error(self, exc: BaseException) -> LocalImportError | None:
        self.classified.append(exc)
        if isinstance(exc, _ResourceExhausted):
            return LocalImportError(
                "This session is too large to import: one message is 5 MB after compression "
                "(limit 4 MB).",
                import_code=ImportErrorCode.SESSION_TOO_LARGE,
                code=ErrorCode.INVALID_INPUT,
                http_status=413,
            )
        if isinstance(exc, TimeoutError):
            return LocalImportError(
                "Saving this session timed out (3 messages). Try importing it again.",
                import_code=ImportErrorCode.SESSION_SAVE_TIMEOUT,
                code=ErrorCode.INTERNAL_ERROR,
                http_status=503,
            )
        return None


def _body(**overrides: Any) -> dict[str, Any]:
    return {"host_id": HOST_ID, "source": "all", "limit": 10, **overrides}


async def _stream_with(store: ImportTestStore, sessions: dict[str, Any]) -> list[dict[str, Any]]:
    pair = TunnelPair()
    app = imports_app(store, host_registry=pair.registry, host=host_record())
    with patch_local_sessions(sessions):
        async with pair:
            async with client(app) as http:
                response = await http.post("/v1/imports/local/stream", json=_body())
    assert response.status_code == 200, response.text
    return ndjson(response)


def _fail_append_for(store: ImportTestStore, external_id: str, exc: BaseException) -> None:
    def on_append(conversation_id: str, _items: list[Any]) -> None:
        if conversation_id == imports_module._import_conversation_id("claude", external_id):
            raise exc

    store.on_append = on_append


def _cli_body(**overrides: Any) -> dict[str, Any]:
    return {
        "source": "claude",
        "external_session_id": "ext-1",
        "workspace": "/repo",
        "items": [
            {
                "type": "message",
                "response_id": "r1",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            }
        ],
        **overrides,
    }


class ImportErrorBoundaryTest(ImportPatchTestCase):
    # ── per-session boundary ─────────────────────────────────────────────────

    def test_unclassified_storage_error_fails_one_session_and_the_batch_continues(self) -> None:
        store = self.new_store()
        _fail_append_for(store, "s1", RuntimeError("grpc: socket closed /secret/path"))
        sessions = {f"s{i}": local_session(f"s{i}") for i in range(3)}
        with self.assertLogs(imports_module.__name__, level=logging.ERROR) as logs:
            events = asyncio.run(_stream_with(store, sessions))
        # The half-written conversation was rolled back.
        assert imports_module._import_conversation_id("claude", "s1") not in store.conversations
        done = events[-1]
        assert done["event"] == "done"
        assert (done["imported"], done["failed"], done["total"], done["complete"]) == (
            2,
            1,
            3,
            True,
        )
        (failed,) = [e for e in events if e["event"] == "failed"]
        assert failed["external_session_id"] == "s1"
        assert failed["code"] == ImportErrorCode.INTERNAL
        assert failed["retryable"] is True
        assert failed["reason"] == (
            "Import stopped because of an internal error. Try again; if it keeps "
            "happening, contact an administrator."
        )
        # The id is a field (shown under Details), not part of the reason.
        error_id = failed["error_id"]
        assert error_id.startswith("err_")
        # The raw exception text stays in the server log only.
        assert "/secret/path" not in str(events)
        log_text = "\n".join(logs.output) + "".join(
            str(record.exc_info[1]) for record in logs.records if record.exc_info
        )
        assert error_id in log_text and "/secret/path" in log_text
        assert not [e for e in events if e["event"] == "error"]

    def test_store_hook_classifies_a_backend_error(self) -> None:
        store = _ClassifyingStore(self.stores.uri)
        _fail_append_for(store, "s0", _ResourceExhausted("message too large 5242880 > 4194304"))
        events = asyncio.run(
            _stream_with(store, {"s0": local_session("s0"), "s1": local_session("s1")})
        )
        (failed,) = [e for e in events if e["event"] == "failed"]
        assert failed["code"] == ImportErrorCode.SESSION_TOO_LARGE
        assert failed["retryable"] is False
        assert failed["reason"].startswith("This session is too large to import")
        assert isinstance(store.classified[0], _ResourceExhausted)
        assert events[-1]["imported"] == 1

    def test_a_failing_hook_degrades_to_internal(self) -> None:
        class _BrokenHookStore(ImportTestStore):
            def classify_import_error(self, exc: BaseException) -> LocalImportError | None:
                raise ValueError("hook bug")

        store = _BrokenHookStore(self.stores.uri)
        _fail_append_for(store, "s0", RuntimeError("boom"))
        events = asyncio.run(_stream_with(store, {"s0": local_session("s0")}))
        (failed,) = [e for e in events if e["event"] == "failed"]
        assert failed["code"] == ImportErrorCode.INTERNAL
        assert events[-1]["complete"] is True

    def test_dedupe_lookup_failure_is_per_session(self) -> None:
        class _FlakyLookupStore(ImportTestStore):
            def find_conversation_by_external_session_id(self, external_session_id: str) -> Any:
                if external_session_id == "s0":
                    raise ConnectionResetError("db went away")
                return super().find_conversation_by_external_session_id(external_session_id)

        events = asyncio.run(
            _stream_with(
                _FlakyLookupStore(self.stores.uri),
                {"s0": local_session("s0"), "s1": local_session("s1")},
            )
        )
        assert [e["external_session_id"] for e in events if e["event"] == "failed"] == ["s0"]
        assert events[-1]["imported"] == 1

    def test_store_abc_default_classifies_nothing(self) -> None:
        assert (
            ConversationStore.classify_import_error(cast(Any, object()), RuntimeError("x")) is None
        )

    # ── host-reported failure codes ──────────────────────────────────────────

    def test_host_failure_codes_pass_through_or_default(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"reason": "No visible messages to import."}, ImportErrorCode.SESSION_UNREADABLE),
            (
                {"reason": "too big", "code": ImportErrorCode.SESSION_TOO_LARGE},
                ImportErrorCode.SESSION_TOO_LARGE,
            ),
            ({"reason": "future", "code": "some_future_code"}, "some_future_code"),
        ]
        for entry, code in cases:
            with self.subTest(entry=entry):
                assert imports_module._host_failure_code(entry) == code

    def test_oversized_item_count_is_session_too_large(self) -> None:
        self.setattr(imports_module, "MAX_IMPORT_ITEMS", 2)
        events = asyncio.run(_stream_with(self.new_store(), {"s0": local_session("s0", items=3)}))
        (failed,) = [e for e in events if e["event"] == "failed"]
        assert (failed["code"], failed["retryable"]) == (ImportErrorCode.SESSION_TOO_LARGE, False)

    # ── the stream always terminates ─────────────────────────────────────────

    def test_unexpected_exception_still_ends_cleanly(self) -> None:
        async def _exploding_stream(**_kwargs: Any):
            # A malformed session (fails alone), then an unexpected crash.
            yield {
                "external_session_id": "s0",
                "items": "not-a-list",
                "source": "claude",
                "total": 4,
            }
            raise KeyError("unexpected")

        self.setattr(imports_module, "_stream_local_sessions_from_host", _exploding_stream)

        async def post(path: str) -> httpx.Response:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            async with client(app) as http:
                return await http.post(path, json=_body())

        buffered = asyncio.run(post("/v1/imports/local"))
        assert buffered.status_code == 500
        error = buffered.json()["error"]
        assert (error["code"], error["import_code"], error["retryable"]) == (
            ErrorCode.INTERNAL_ERROR,
            ImportErrorCode.INTERNAL,
            True,
        )
        assert error["error_id"].startswith("err_")

        events = ndjson(asyncio.run(post("/v1/imports/local/stream")))
        assert [e["event"] for e in events][-3:] == ["failed", "error", "done"]
        error = events[-2]
        assert (error["code"], error["retryable"]) == (ImportErrorCode.INTERNAL, True)
        assert error["error_id"] in error["message"]
        assert (events[-1]["total"], events[-1]["complete"], events[-1]["failed"]) == (4, False, 1)

    def test_done_total_is_null_when_the_host_never_said(self) -> None:
        async def _empty_stream(**_kwargs: Any):
            if False:  # pragma: no cover - makes this an async generator
                yield {}

        self.setattr(imports_module, "_stream_local_sessions_from_host", _empty_stream)

        async def scenario() -> list[dict[str, Any]]:
            pair = TunnelPair()
            app = imports_app(self.new_store(), host_registry=pair.registry, host=host_record())
            async with client(app) as http:
                response = await http.post("/v1/imports/local/stream", json=_body())
            return ndjson(response)

        assert asyncio.run(scenario()) == [
            {
                "event": "done",
                "imported": 0,
                "already_imported": 0,
                "failed": 0,
                "failures": [],
                "total": None,
                "complete": True,
            }
        ]

    # ── /v1/imports (CLI) classified failures ────────────────────────────────

    def test_cli_import_returns_classified_status(self) -> None:
        cases: list[tuple[BaseException, int, str]] = [
            (
                _ResourceExhausted("Frame size 5242880 exceeds maximum"),
                413,
                ImportErrorCode.SESSION_TOO_LARGE,
            ),
            (TimeoutError("deadline"), 503, ImportErrorCode.SESSION_SAVE_TIMEOUT),
        ]
        for exc, status, import_code in cases:
            with self.subTest(import_code=import_code):
                store = _ClassifyingStore(self.stores.uri)
                store.on_append = _raiser(exc)
                response = asyncio.run(_post_cli(store))
                assert response.status_code == status
                error = response.json()["error"]
                assert error["import_code"] == import_code
                assert error["retryable"] is (import_code == ImportErrorCode.SESSION_SAVE_TIMEOUT)
                assert error["message"] != "An internal error occurred."
                assert store.conversations == {}  # nothing half-written is left behind

    def test_cli_import_rejections_say_a_retry_cannot_help(self) -> None:
        unknown_item = {"type": "no_such_item_type", "response_id": "r1", "data": {}}
        cases: list[tuple[str, dict[str, Any], int, str]] = [
            ("unknown item type", {"items": [unknown_item]}, 400, ErrorCode.INVALID_INPUT),
            ("missing project", {"project_id": "proj_missing"}, 404, ErrorCode.NOT_FOUND),
        ]
        for name, overrides, status, code in cases:
            with self.subTest(name):
                app = imports_app(
                    self.new_store(), host_registry=HostRegistry(), host=host_record()
                )

                async def post(
                    app: Any = app, overrides: dict[str, Any] = overrides
                ) -> httpx.Response:
                    async with client(app) as http:
                        return await http.post("/v1/imports", json=_cli_body(**overrides))

                response = asyncio.run(post())
                assert response.status_code == status, response.text
                error = response.json()["error"]
                # The global code and status stay; the import code says not to retry.
                assert (error["code"], error["import_code"], error["retryable"]) == (
                    code,
                    ImportErrorCode.INVALID_REQUEST,
                    False,
                )

    def test_a_rejected_host_session_is_not_retryable(self) -> None:
        store = self.new_store()
        _fail_append_for(store, "s0", OmnigentError("Not allowed.", code=ErrorCode.FORBIDDEN))
        events = asyncio.run(_stream_with(store, {"s0": local_session("s0")}))
        (failed,) = [e for e in events if e["event"] == "failed"]
        assert (failed["code"], failed["retryable"]) == (ImportErrorCode.INVALID_REQUEST, False)

    def test_another_users_session_is_refused_without_a_retry(self) -> None:
        permissions = self.stores.permission_store()
        store = self.new_store()

        async def scenario(user: str) -> httpx.Response:
            app = imports_app(
                store,
                host_registry=HostRegistry(),
                host=host_record(),
                permission_store=permissions,
                user_id=user,
            )
            async with client(app) as http:
                return await http.post("/v1/imports", json=_cli_body())

        assert asyncio.run(scenario("alice@example.com")).status_code == 201
        refused = asyncio.run(scenario("bob@example.com"))
        assert refused.status_code in (403, 404), refused.text
        error = refused.json()["error"]
        assert (error["import_code"], error["retryable"]) == (
            ImportErrorCode.INVALID_REQUEST,
            False,
        )

    def test_cli_import_unclassified_error_stays_a_500(self) -> None:
        store = _ClassifyingStore(self.stores.uri)
        store.on_append = _raiser(RuntimeError("unrecognized"))
        assert asyncio.run(_post_cli(store)).status_code == 500

    def test_cli_import_store_classification_wins_over_an_upstream_denial(self) -> None:
        class _DenialClassifyingStore(ImportTestStore):
            def classify_import_error(self, exc: BaseException) -> LocalImportError | None:
                if not is_permission_denied_rpc_error(exc):
                    return None
                return LocalImportError(
                    "Saving this session was denied.",
                    import_code=ImportErrorCode.SESSION_SAVE_DENIED,
                    code=ErrorCode.FORBIDDEN,
                    http_status=403,
                )

        store = _DenialClassifyingStore(self.stores.uri)
        store.on_append = _raiser(_make_rpc_error("PERMISSION_DENIED"))
        response = asyncio.run(_post_cli(store))
        assert response.status_code == 403, response.text
        assert response.json()["error"]["import_code"] == ImportErrorCode.SESSION_SAVE_DENIED


def _raiser(exc: BaseException) -> Any:
    def on_append(_conversation_id: str, _items: list[Any]) -> None:
        raise exc

    return on_append


async def _post_cli(store: ImportTestStore) -> httpx.Response:
    app = imports_app(store, host_registry=HostRegistry(), host=host_record())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        return await http.post("/v1/imports", json=_cli_body())


def _stream_body(**overrides: Any) -> dict[str, Any]:
    return {"host_id": HOST_ID, "source": "all", "limit": 10, **overrides}


def _events(records: list[logging.LogRecord], name: str) -> list[dict[str, Any]]:
    return [
        dict(getattr(record, "attributes", {}))
        for record in records
        if getattr(record, "event_name", None) == name
    ]


async def _stream(pair: TunnelPair, store: ImportTestStore) -> list[dict[str, Any]]:
    app = imports_app(store, host_registry=pair.registry, host=host_record())
    async with client(app) as http:
        response = await http.post("/v1/imports/local/stream", json=_stream_body())
    assert response.status_code == 200, response.text
    return ndjson(response)


class UnknownHostImportTest(ImportPatchTestCase):
    def test_cli_import_with_an_unregistered_host_rejects_with_connect_message(self) -> None:
        store = self.new_store()
        app = imports_app(store, host_registry=None, host=None, user_id="u@example.com")
        body = {
            "source": "codex",
            "external_session_id": "0199a5c0-1234-7abc-8def-0123456789ab",
            "workspace": "/repo",
            "host_id": "host_never_connected_here",
            "items": [
                {
                    "type": "message",
                    "response_id": "r",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                }
            ],
        }

        async def scenario() -> tuple[httpx.Response, dict[str, str]]:
            from omnigent.debug_logging import (
                current_request_audit_attrs,
                reset_request_audit_attrs,
            )

            reset_request_audit_attrs()
            async with client(app) as http:
                response = await http.post("/v1/imports", json=body)
            return response, current_request_audit_attrs()

        response, _attrs = asyncio.run(scenario())
        assert response.status_code == 404, response.text
        error = response.json()["error"]
        assert error["import_code"] == ImportErrorCode.HOST_NOT_CONNECTED
        assert "omnigent host --server" in error["message"]
        assert not store.conversations  # Nothing persisted

    def test_another_users_host_is_still_refused(self) -> None:
        other = types.SimpleNamespace(
            **{**host_record().__dict__, "user_id": "someone-else@example.com"}
        )
        app = imports_app(self.new_store(), host=other, user_id="u@example.com")  # type: ignore[arg-type]
        body = {
            "source": "codex",
            "external_session_id": "0199a5c0-1234-7abc-8def-0123456789ab",
            "workspace": "/repo",
            "host_id": HOST_ID,
            "items": [
                {"type": "message", "response_id": "r", "data": {"role": "user", "content": []}}
            ],
        }

        async def scenario() -> httpx.Response:
            async with client(app) as http:
                return await http.post("/v1/imports", json=body)

        assert asyncio.run(scenario()).status_code == 403


class AuditRowTest(ImportPatchTestCase):
    """The real server's handlers put import codes and schema paths on the audit row."""

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        metadata_uri = f"sqlite:///{path / 'metadata.db'}"
        conversation_uri = f"sqlite:///{path / 'conversations.db'}"
        self.hosts = HostStore(metadata_uri)
        agents = SqlAlchemyAgentStore(metadata_uri, conversation_uri)
        conversations = _BackendClassifyingStore(metadata_uri, conversation_uri)
        self.conversations = conversations
        files = SqlAlchemyFileStore(metadata_uri)
        artifacts = LocalArtifactStore(str(path / "artifacts"))
        cache = AgentCache(artifact_store=artifacts, cache_dir=path / "cache")
        init_runtime(
            conversation_store=conversations,
            agent_store=agents,
            agent_cache=cache,
            file_store=files,
            artifact_store=artifacts,
        )
        app = create_app(
            agent_store=agents,
            conversation_store=conversations,
            file_store=files,
            artifact_store=artifacts,
            agent_cache=cache,
            host_store=self.hosts,
            project_store=SqlAlchemyProjectStore(metadata_uri),
            auth_provider=UnifiedAuthProvider("header", local_single_user=False),
        )
        self.addCleanup(clear_engine_cache)
        self.app = app
        self.audit: list[tuple[str, str, dict[str, str]]] = []

        def record(
            operation: str, phase: str, *, session_id: str | None, **attributes: str
        ) -> None:
            self.audit.append((operation, phase, attributes))

        self.setattr(app_module, "_emit_audit_event", record)
        self.client = self.enterContext(
            TestClient(app, headers={"X-Forwarded-Email": "u@example.com"})
        )

    @contextlib.contextmanager
    def _failing_statements(self, pattern: str, error: Exception | None = None) -> Iterator[None]:
        """Fail statements matching ``pattern`` in the driver, by default as a lost database."""
        matches = re.compile(pattern, re.DOTALL)

        def fail(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
            if matches.match(statement.lstrip()):
                raise error or sa.exc.OperationalError(
                    statement, parameters, sqlite3.OperationalError(_DRIVER_ERROR)
                )

        engines = dict.fromkeys(
            [self.conversations._engine, self.conversations._conv_engine, self.hosts._engine]
        )
        for engine in engines:
            sa.event.listen(engine, "before_cursor_execute", fail)
        try:
            yield
        finally:
            for engine in engines:
                sa.event.remove(engine, "before_cursor_execute", fail)

    def _final(self, operation: str) -> dict[str, str]:
        return next(
            attrs
            for op, phase, attrs in reversed(self.audit)
            if op == operation and phase != "start"
        )

    def test_offline_host_409_names_the_import_code_and_host(self) -> None:
        self.hosts.upsert_on_connect(HOST_ID, "studio-mac", "u@example.com")
        self.hosts.set_offline(HOST_ID)
        response = self.client.post("/v1/imports/local/stream", json=_stream_body())
        assert response.status_code == 409, response.text
        attrs = self._final("import_local_sessions_stream")
        assert attrs["import_code"] == ImportErrorCode.HOST_OFFLINE
        assert attrs["host_id"] == HOST_ID
        assert attrs["status"] == "409"

    def test_wrong_replica_keeps_the_routing_fields_and_names_the_import_code(self) -> None:
        # A live host on another replica: the body must still name the slice key
        # a keyless request re-addresses with, as every wrong_replica refusal does.
        self.setattr(_host_launch, "_deployment_is_sharded", lambda: True)
        self.hosts.upsert_on_connect(HOST_ID, "studio-mac", "u@example.com")
        response = self.client.post("/v1/imports/local/stream", json=_stream_body())
        assert response.status_code == 400, response.text
        error = response.json()["error"]
        assert error["code"] == ErrorCode.WRONG_REPLICA
        assert error["slice_key_header"] == OMNIGENT_SLICE_KEY_HEADER
        assert error["slice_key"] == HOST_ID
        assert error["import_code"] == ImportErrorCode.HOST_UNREACHABLE
        assert error["retryable"] is True
        assert error["host_name"] == "studio-mac"
        assert self._final("import_local_sessions_stream")["import_code"] == (
            ImportErrorCode.HOST_UNREACHABLE
        )

    def test_validation_422_names_the_rejected_field(self) -> None:
        response = self.client.post(
            "/v1/imports/local/stream", json=_stream_body(limit=5000, source="nope")
        )
        assert response.status_code == 422, response.text
        attrs = self._final("import_local_sessions_stream")
        entries = attrs["validation_errors"].split(";")
        assert attrs["validation_error_count"] == str(len(entries))
        assert "body.limit:less_than_equal" in entries
        assert any(entry.startswith("body.source") for entry in entries)
        assert (
            "5000" not in attrs["validation_errors"] and "nope" not in attrs["validation_errors"]
        )

    def test_validation_paths_drop_values_and_indices(self) -> None:
        class _Body(BaseModel):
            items: list[imports_module.ImportItemInput]
            metadata: dict[str, str]

        summary = app_module._validation_audit_errors(
            [
                {"loc": ("body", "items", 3, "data"), "type": "missing"},
                {"loc": ("body", "metadata", "user typed key!"), "type": "string_type"},
                # A caller's key that looks like a field name is still the caller's.
                {"loc": ("body", "metadata", "api_token_abc123"), "type": "string_type"},
                {"loc": ("body", "items", 0, "data", "caller_key"), "type": "missing"},
                {"loc": ("body", "not_a_field"), "type": "extra_forbidden"},
                {"loc": "not-a-tuple", "type": "x y"},
                *({"loc": ("body", f"f{n}"), "type": "missing"} for n in range(20)),
            ],
            _Body,
        )
        entries = summary.split(";")
        assert entries[:6] == [
            "body.items.*.data:missing",
            "body.metadata.*:string_type",
            "body.metadata.*:string_type",
            "body.items.*.data.*:missing",
            "body.?:extra_forbidden",
            "?:?",
        ]
        assert "api_token_abc123" not in summary and "caller_key" not in summary
        assert len(entries) == 8

    def test_cli_import_whose_lookup_fails_is_classified_and_saves_nothing(self) -> None:
        with (
            self._failing_statements(_reads_of("conversations")),
            self.assertLogs(imports_module.__name__, level=logging.ERROR) as logs,
        ):
            response = self.client.post("/v1/imports", json=_cli_body())
        assert response.status_code == 500, response.text
        error = response.json()["error"]
        assert (error["code"], error["import_code"], error["retryable"]) == (
            ErrorCode.INTERNAL_ERROR,
            ImportErrorCode.INTERNAL,
            True,
        )
        error_id = error["error_id"]
        assert error_id.startswith("err_")
        # The driver's text and the SQL stay in the log line the id finds.
        assert _DRIVER_ERROR not in response.text and "SELECT" not in response.text
        (record,) = [r for r in logs.records if getattr(r, "error_id", None) == error_id]
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], sa.exc.OperationalError)
        assert _DRIVER_ERROR in str(record.exc_info[1])
        attrs = self._final("import_session")
        assert (attrs["import_code"], attrs["error_id"]) == (ImportErrorCode.INTERNAL, error_id)
        assert self.conversations.find_conversation_by_external_session_id("ext-1") is None
        assert (
            self.conversations.get_conversation(
                imports_module._import_conversation_id("claude", "ext-1")
            )
            is None
        )

    def test_host_import_whose_host_lookup_fails_is_classified(self) -> None:
        for path, operation in (
            ("/v1/imports/local", "import_local_sessions"),
            ("/v1/imports/local/stream", "import_local_sessions_stream"),
        ):
            with self.subTest(path):
                with self._failing_statements(_reads_of("hosts")):
                    response = self.client.post(path, json=_stream_body())
                assert response.status_code == 500, response.text
                error = response.json()["error"]
                assert (error["code"], error["import_code"], error["retryable"]) == (
                    ErrorCode.INTERNAL_ERROR,
                    ImportErrorCode.INTERNAL,
                    True,
                )
                assert error["error_id"].startswith("err_")
                assert _DRIVER_ERROR not in response.text
                assert self._final(operation)["error_id"] == error["error_id"]

    def test_an_upstream_cancel_or_denial_keeps_the_servers_answer(self) -> None:
        # Not storage faults, so not `internal`: answered as on any other route.
        lenient = self.enterContext(
            TestClient(
                self.app,
                raise_server_exceptions=False,
                headers={"X-Forwarded-Email": "u@example.com"},
            )
        )
        for step, pattern in (
            ("lookup", _reads_of("conversations")),
            ("save", r"INSERT INTO conversations\b"),
        ):
            for status_name, status, code in (
                ("CANCELLED", 499, ErrorCode.UPSTREAM_CANCELLED),
                ("PERMISSION_DENIED", 403, ErrorCode.UPSTREAM_PERMISSION_DENIED),
            ):
                with self.subTest(step=step, status=status_name):
                    with self._failing_statements(pattern, _make_rpc_error(status_name)):
                        response = lenient.post("/v1/imports", json=_cli_body())
                    assert response.status_code == status, response.text
                    error = response.json()["error"]
                    assert error["code"] == code
                    assert "import_code" not in error

    def test_malformed_ids_are_not_found(self) -> None:
        # A value no id column can hold addresses no row: 404, as on every route.
        cases = (
            ("/v1/imports", _cli_body(project_id=_MALFORMED_ID)),
            ("/v1/imports", _cli_body(host_id=_MALFORMED_ID)),
            ("/v1/imports/local", _stream_body(host_id=_MALFORMED_ID)),
            ("/v1/imports/local/stream", _stream_body(host_id=_MALFORMED_ID)),
        )
        for path, body in cases:
            with self.subTest(path=path, body=sorted(body)):
                response = self.client.post(path, json=body)
                assert response.status_code == 404, response.text
                assert response.json()["error"] == {
                    "code": ErrorCode.NOT_FOUND,
                    "message": "Not found.",
                }

    def _host_import(
        self, path: str, *, failing: str, error: Exception, sessions: int = 2
    ) -> httpx.Response:
        """Import from a live host through the real app, failing each ``failing`` statement."""
        self.hosts.upsert_on_connect(HOST_ID, "laptop", "u@example.com")

        async def scenario() -> httpx.Response:
            pair = TunnelPair(registry=self.app.state.host_registry)
            transport = httpx.ASGITransport(app=self.app, raise_app_exceptions=False)
            async with (
                pair,
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://test",
                    headers={"X-Forwarded-Email": "u@example.com"},
                ) as http,
            ):
                return await http.post(path, json=_stream_body())

        with (
            patch_local_sessions({f"s{i}": local_session(f"s{i}") for i in range(sessions)}),
            self._failing_statements(failing, error),
        ):
            return asyncio.run(scenario())

    def test_a_mapped_failure_in_a_host_session_keeps_its_code(self) -> None:
        mapped: tuple[tuple[str, Callable[[], Exception], int, str, bool], ...] = (
            (
                "cancelled",
                lambda: _make_rpc_error("CANCELLED"),
                499,
                ErrorCode.UPSTREAM_CANCELLED,
                True,
            ),
            (
                "denied",
                lambda: _make_rpc_error("PERMISSION_DENIED"),
                403,
                ErrorCode.UPSTREAM_PERMISSION_DENIED,
                False,
            ),
            # A ValueError, so it must not read as a malformed transcript.
            (
                "undecodable",
                lambda: EnvelopeDecodeError("stored row is corrupt"),
                500,
                ErrorCode.STORED_CONTENT_UNREADABLE,
                False,
            ),
        )
        for step, failing in (
            ("lookup", _EXTERNAL_ID_LOOKUP),
            ("save", r"INSERT INTO conversations\b"),
        ):
            for name, make_error, status, code, retryable in mapped:
                with self.subTest(step=step, error=name):
                    # The buffered route answers before its body, as on any route.
                    buffered = self._host_import(
                        "/v1/imports/local", failing=failing, error=make_error()
                    )
                    assert buffered.status_code == status, buffered.text
                    error = buffered.json()["error"]
                    assert error["code"] == code
                    assert "import_code" not in error
                    # The stream has sent its 200, so each session says what stopped it.
                    events = ndjson(
                        self._host_import(
                            "/v1/imports/local/stream", failing=failing, error=make_error()
                        )
                    )
                    failed = [e for e in events if e["event"] == "failed"]
                    assert [(e["code"], e["retryable"]) for e in failed] == [(code, retryable)] * 2
                    assert events[-1]["event"] == "done" and events[-1]["complete"] is True
                    assert not [e for e in events if e["event"] == "error"]

    def test_the_store_hook_still_classifies_an_upstream_denial_first(self) -> None:
        denied = _make_rpc_error("PERMISSION_DENIED")
        denied.session_folder_denied = True  # type: ignore[attr-defined]
        save = r"INSERT INTO conversations\b"
        with self._failing_statements(save, denied):
            cli = self.client.post("/v1/imports", json=_cli_body())
        assert cli.status_code == 403, cli.text
        assert cli.json()["error"]["import_code"] == ImportErrorCode.SESSION_SAVE_DENIED
        buffered = self._host_import("/v1/imports/local", failing=save, error=denied)
        assert buffered.status_code == 200, buffered.text
        assert {f["code"] for f in buffered.json()["failures"]} == {
            ImportErrorCode.SESSION_SAVE_DENIED
        }
        events = ndjson(self._host_import("/v1/imports/local/stream", failing=save, error=denied))
        assert {e["code"] for e in events if e["event"] == "failed"} == {
            ImportErrorCode.SESSION_SAVE_DENIED
        }

    def test_the_store_hook_classifies_a_value_error_on_both_host_routes(self) -> None:
        # A ValueError, which must reach the hook rather than read as a bad transcript.
        oversized = EnvelopeSizeError("value exceeds its column's bound")
        save = r"INSERT INTO conversations\b"
        buffered = self._host_import("/v1/imports/local", failing=save, error=oversized)
        assert buffered.status_code == 200, buffered.text
        assert {(f["code"], f["retryable"]) for f in buffered.json()["failures"]} == {
            (ImportErrorCode.SESSION_TOO_LARGE, False)
        }
        events = ndjson(
            self._host_import("/v1/imports/local/stream", failing=save, error=oversized)
        )
        assert {e["code"] for e in events if e["event"] == "failed"} == {
            ImportErrorCode.SESSION_TOO_LARGE
        }


class _BackendClassifyingStore(SqlAlchemyConversationStore):
    """Classifies what a backend's hook can: a denial it marks as its own, an oversized value."""

    def classify_import_error(self, exc: BaseException) -> LocalImportError | None:
        if getattr(exc, "session_folder_denied", False):
            return LocalImportError(
                "Saving this session was denied.",
                import_code=ImportErrorCode.SESSION_SAVE_DENIED,
                code=ErrorCode.FORBIDDEN,
                http_status=403,
            )
        if isinstance(exc, EnvelopeSizeError):
            return LocalImportError(
                "This session is too large to import.",
                import_code=ImportErrorCode.SESSION_TOO_LARGE,
                code=ErrorCode.INVALID_INPUT,
                http_status=413,
            )
        return None


def _reads_of(table: str) -> str:
    return rf"SELECT\b.*\bFROM {table}\b"


# Not a 32-hex id, so no ``Uuid16`` column can bind it.
_MALFORMED_ID = "not-a-uuid"

# A host import's per-session dedupe read.
_EXTERNAL_ID_LOOKUP = (
    r"SELECT\b.*\bFROM omnigent_conversation_metadata\b.*\bexternal_session_id = "
)


# Driver text that can name a path, so must never reach a response.
_DRIVER_ERROR = "disk I/O error reading /srv/private/omnigent.db"


if __name__ == "__main__":
    unittest.main()
