"""Capture request activity records in tests.

The ``request_activity_records`` fixture turns the records on through their real
gates, the ``OMNIGENT_TELEMETRY_ENABLED`` opt-in and a live serving provider with
the ``request_activity_records`` feature on, and points the request activity logger
at an in-memory OpenTelemetry logger provider. The global logger provider is
set-once, so it is left alone.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from omnigent.server import feature_flags, request_activity
from omnigent.server.feature_flags import (
    FEATURES_ENV_VAR,
    Feature,
    FeatureFlags,
    resolve_feature_flags,
)

TELEMETRY_KNOB = "OMNIGENT_TELEMETRY_ENABLED"
REQUEST_ACTIVITY_FEATURE = "request_activity_records"


class ServedFeature:
    """A live serving provider whose ``request_activity_records`` a test can flip."""

    def __init__(self, on: bool = True) -> None:
        self.on = on

    def __call__(self) -> FeatureFlags:
        return resolve_feature_flags(
            {FEATURES_ENV_VAR: REQUEST_ACTIVITY_FEATURE if self.on else ""}
        )


class CapturedRecords:
    """The request activity records emitted while the fixture is active."""

    def __init__(self, exporter: InMemoryLogRecordExporter, served: ServedFeature) -> None:
        self._exporter = exporter
        # Set ``served.on`` to turn the feature on or off between, or during, requests.
        self.served = served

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

    Sets the ``OMNIGENT_TELEMETRY_ENABLED`` master opt-in and serves the
    ``request_activity_records`` feature live, so the records pass the real gates. A
    server created in the test serves its own flags, so ``OMNIGENT_FEATURES`` names the
    feature too. Only the logger provider is replaced.
    """
    monkeypatch.setenv(TELEMETRY_KNOB, "true")
    monkeypatch.setenv(FEATURES_ENV_VAR, REQUEST_ACTIVITY_FEATURE)
    served = ServedFeature()
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", served)
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = provider.get_logger(request_activity.REQUEST_ACTIVITY_LOGGER_NAME)
    monkeypatch.setattr(request_activity, "_request_activity_logger", lambda: logger)
    try:
        yield CapturedRecords(exporter, served)
    finally:
        provider.shutdown()


def serve_records_in(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the records on in *app*'s own flags, for an app built with fixed flags.

    A server serves ``app.state.feature_flags``; only ``request_activity_records`` is
    added, so every other flag the app was built with stays as it was.
    """
    flags = app.state.feature_flags
    monkeypatch.setattr(
        app.state,
        "feature_flags",
        dataclasses.replace(
            flags, enabled_features=flags.enabled_features | {Feature.REQUEST_ACTIVITY_RECORDS}
        ),
    )
