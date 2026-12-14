"""Off-loop debug-log row building.

``DebugLogHandler.emit`` freezes the record and its ambient context on the calling
thread; redaction, traceback text, attribute coercion and ``uuid4`` run on the
uploader thread when it collects the batch. These tests pin that split and the
behavior that must not change across it.
"""

from __future__ import annotations

import contextvars
import logging
import sys
import threading

import pytest

from omnigent import debug_logging as dl

_SECRET = "Bearer abcdef0123456789xyz"


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        dl.PRIMARY_SESSION_ID_ENV_VAR,
        dl.RUNNER_ID_ENV_VAR,
        dl.USER_ID_ENV_VAR,
        dl.ORIGIN_WORKSPACE_ID_ENV_VAR,
        dl.APP_NAME_ENV_VAR,
        dl.SERVER_URL_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)


class _GatedSink:
    """A sink whose first upload blocks until released, so later records stay queued."""

    def __init__(self, source: str) -> None:
        self.in_flight = threading.Event()
        self.release = threading.Event()
        self.rows: list[dl.DebugLogRow] = []

        def send(batch: list[dl.DebugLogRow]) -> None:
            if not self.in_flight.is_set():
                self.in_flight.set()
                self.release.wait(timeout=5.0)
            self.rows.extend(batch)

        self.handler = dl.DebugLogHandler(source, send)
        self.logger = logging.getLogger(f"test.debug_logging.offloop.{id(self)}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logger.addHandler(self.handler)

    def start_blocked(self) -> None:
        """Emit one record and wait until the uploader holds it in an upload."""
        self.logger.info("first")
        assert self.in_flight.wait(timeout=5.0)

    def close(self) -> None:
        self.release.set()
        self.logger.removeHandler(self.handler)
        self.handler.close(timeout=5.0)


def _record(msg: str, args: tuple[object, ...] = (), exc_info: object = None) -> logging.LogRecord:
    return logging.LogRecord("omnigent.offloop", logging.INFO, __file__, 1, msg, args, exc_info)  # type: ignore[arg-type]


def test_emit_runs_no_redaction_or_uuid_on_calling_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    redact_threads: list[threading.Thread] = []
    uuid_threads: list[threading.Thread] = []
    real_redact = dl.redact_log_text
    real_uuid4 = dl.uuid.uuid4

    def spy_redact(text: str, **kwargs: object) -> str:
        redact_threads.append(threading.current_thread())
        return real_redact(text, **kwargs)  # type: ignore[arg-type]

    def spy_uuid4() -> object:
        uuid_threads.append(threading.current_thread())
        return real_uuid4()

    monkeypatch.setattr(dl, "redact_log_text", spy_redact)
    monkeypatch.setattr(dl.uuid, "uuid4", spy_uuid4)
    sink = _GatedSink("runner")
    try:
        sink.start_blocked()
        redact_threads.clear()
        uuid_threads.clear()
        sink.logger.info("token=%s", _SECRET)
        # The uploader is held in an upload, so no row work can have run anywhere
        # but the uploader thread, and emit() itself ran none.
        assert redact_threads == []
        assert uuid_threads == []
    finally:
        sink.close()

    worker = sink.handler._thread
    assert redact_threads and all(t is worker for t in redact_threads)
    assert uuid_threads and all(t is worker for t in uuid_threads)
    assert [r["message"] for r in sink.rows] == ["first", "token=[REDACTED]"]
    assert all(len(str(r["log_id"])) == 32 for r in sink.rows)


def test_queued_row_matches_synchronous_record_to_row() -> None:
    try:
        raise ValueError("boom password=zzz")
    except ValueError:
        exc_info = sys.exc_info()
    sink = _GatedSink("runner")
    record = _record("args %s", ("Bearer q1w2e3r4t5y6u7i8",), exc_info=exc_info)
    record.attributes = {"job": "j1", "tok": _SECRET, "gone": None}  # type: ignore[attr-defined]

    def emit_under_context() -> dict[str, object]:
        with dl.log_attributes_scope(scope_key="scoped"), dl.current_session_id_scope("sess-A"):
            with dl.current_user_id_scope("user-A"):
                dl.set_current_request_id("req-A")
                expected = dl.record_to_row(record, "runner")
                sink.logger.handle(record)
                return expected

    try:
        sink.start_blocked()
        expected = contextvars.Context().run(emit_under_context)
    finally:
        sink.close()
    got = sink.rows[1]
    for row in (expected, got):
        row.pop("log_id")
        row.pop("client_time")
    assert got == expected


def test_emit_captures_ambient_context_at_emit_time() -> None:
    sink = _GatedSink("runner")
    try:
        sink.start_blocked()

        def emit_then_change_context() -> None:
            with (
                dl.current_session_id_scope("sess-emit"),
                dl.current_user_id_scope("user-emit"),
                dl.log_attributes_scope(job="job-1"),
            ):
                dl.set_current_request_id("req-emit")
                dl.set_current_runner_id("runner-emit")
                sink.logger.info("captured")
            # The emitting context moves on before the uploader builds the row.
            dl.set_current_session_id("sess-later")
            dl.set_current_request_id("req-later")
            dl.set_current_runner_id("runner-later")
            sink.logger.info("after")

        contextvars.Context().run(emit_then_change_context)
    finally:
        sink.close()

    captured, after = sink.rows[1], sink.rows[2]
    assert captured["session_id"] == "sess-emit"
    assert captured["user_id"] == "user-emit"
    attrs = captured["attributes"]
    assert isinstance(attrs, dict)
    assert attrs["job"] == "job-1"
    assert attrs["request_id"] == "req-emit"
    assert attrs["runner_id"] == "runner-emit"
    assert after["session_id"] == "sess-later"
    assert after["attributes"]["request_id"] == "req-later"  # type: ignore[index]


def test_emit_freezes_message_args_and_attributes() -> None:
    sink = _GatedSink("runner")
    try:
        sink.start_blocked()
        items = ["a"]
        attrs = {"k": "v1"}
        record = _record("items=%s", (items,))
        record.attributes = attrs  # type: ignore[attr-defined]
        sink.logger.handle(record)
        items.append("b")
        attrs["k"] = "v2"
    finally:
        sink.close()
    row = sink.rows[1]
    assert row["message"] == "items=['a']"
    assert row["attributes"]["k"] == "v1"  # type: ignore[index]


def test_queue_overflow_sheds_oldest_pending_records(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl, "_QUEUE_MAX_RECORDS", 3)
    sink = _GatedSink("runner")
    try:
        sink.start_blocked()
        for i in range(1, 9):
            sink.logger.info("m%d", i)
    finally:
        sink.close()
    # Queue holds 3: the newest survive and close() drains them all after release.
    assert [r["message"] for r in sink.rows] == ["first", "m6", "m7", "m8"]


def test_close_drains_queued_rows_built_off_loop() -> None:
    sink = _GatedSink("runner")
    try:
        sink.start_blocked()
        for i in range(20):
            sink.logger.info("row %d", i)
    finally:
        sink.close()
    assert [r["message"] for r in sink.rows] == ["first", *[f"row {i}" for i in range(20)]]


def test_process_identity_follows_env_and_memoizes(monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: list[str | None] = []

    def counting_parse(url: str | None) -> tuple[str | None, str | None]:
        parsed.append(url)
        return ("my-app", "4242") if url else (None, None)

    monkeypatch.setattr(dl, "_parse_databricks_app_host", counting_parse)
    monkeypatch.setattr(dl, "_identity_memo", None)
    monkeypatch.setenv(dl.SERVER_URL_ENV_VAR, "https://app.example.test")

    assert dl._process_identity() == ("4242", "my-app")
    assert dl._process_identity() == ("4242", "my-app")
    assert len(parsed) == 1  # steady state: a tuple compare, no URL parse

    monkeypatch.setenv(dl.APP_NAME_ENV_VAR, "renamed")
    assert dl._process_identity() == ("4242", "renamed")
    assert len(parsed) == 2

    monkeypatch.setenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR, "777")
    assert dl._process_identity() == ("777", "renamed")

    monkeypatch.delenv(dl.SERVER_URL_ENV_VAR)
    monkeypatch.delenv(dl.ORIGIN_WORKSPACE_ID_ENV_VAR)
    monkeypatch.delenv(dl.APP_NAME_ENV_VAR)
    assert dl._process_identity() == (None, None)


def test_emitted_rows_carry_identity_from_env_at_emit_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dl, "_identity_memo", None)
    monkeypatch.setenv(dl.APP_NAME_ENV_VAR, "first-app")
    sink = _GatedSink("runner")
    try:
        sink.start_blocked()
        sink.logger.info("before change")
        monkeypatch.setenv(dl.APP_NAME_ENV_VAR, "second-app")
        sink.logger.info("after change")
    finally:
        sink.close()
    assert [r["app_name"] for r in sink.rows[1:]] == ["first-app", "second-app"]
