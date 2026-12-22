"""Capture request activity records in tests.

The ``request_activity_records`` fixture turns the records on through their real
environment knobs and points the request activity logger at an in-memory
OpenTelemetry logger provider. The global provider is set-once, so it is left alone.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from omnigent.server import request_activity

REQUEST_ACTIVITY_KNOB = "OMNIGENT_OTEL_REQUEST_ACTIVITY_LOGS"
TELEMETRY_KNOB = "OMNIGENT_TELEMETRY_ENABLED"


class CapturedRecords:
    """The request activity records emitted while the fixture is active."""

    def __init__(self, exporter: InMemoryLogRecordExporter) -> None:
        self._exporter = exporter

    def names(self) -> list[str | None]:
        """Event names of every record, in emit order."""
        return [record.log_record.event_name for record in self._exporter.get_finished_logs()]

    def named(self, event_name: str) -> list[dict[str, Any]]:
        """Attributes of each record named *event_name*, in emit order."""
        return [
            dict(record.log_record.attributes or {})
            for record in self._exporter.get_finished_logs()
            if record.log_record.event_name == event_name
        ]

    def clear(self) -> None:
        self._exporter.clear()


@pytest.fixture()
def request_activity_records(monkeypatch: pytest.MonkeyPatch) -> Iterator[CapturedRecords]:
    """Request activity records on, captured in memory.

    Sets ``OMNIGENT_OTEL_REQUEST_ACTIVITY_LOGS`` and its ``OMNIGENT_TELEMETRY_ENABLED``
    master opt-in, so the records pass the real consent check. Only the logger
    provider is replaced.
    """
    monkeypatch.setenv(REQUEST_ACTIVITY_KNOB, "true")
    monkeypatch.setenv(TELEMETRY_KNOB, "true")
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = provider.get_logger(request_activity.REQUEST_ACTIVITY_LOGGER_NAME)
    monkeypatch.setattr(request_activity, "_request_activity_logger", lambda: logger)
    try:
        yield CapturedRecords(exporter)
    finally:
        provider.shutdown()
