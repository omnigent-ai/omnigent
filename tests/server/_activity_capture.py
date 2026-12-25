"""Capture server activity reports in tests.

``activity_reports`` installs a recording observer the way an embedding
application does, through ``install_server_activity_observer``.
``tests/server/conftest.py`` imports it, so every server test can request it,
and its autouse fixture puts the do-nothing observer back.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import ActivityReport, RelayStreamObserver


class RecordingRelayStream:
    """Records what one relayed runner stream shows its observer."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.saw_events: list[tuple[str, Mapping[str, Any]]] = []
        self.delivered_events: list[tuple[str, Mapping[str, Any]]] = []
        self.turn_ends: list[tuple[Mapping[str, Any], object]] = []

    def saw(self, evt_type: str, event: Mapping[str, Any]) -> None:
        self.saw_events.append((evt_type, event))

    def delivered(self, evt_type: str, event: Mapping[str, Any]) -> None:
        self.delivered_events.append((evt_type, event))

    def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        self.turn_ends.append((event, response_id))


class RecordingObserver:
    """Records every report it is handed, and every relayed stream it is offered.

    :param watch_relay: Whether :meth:`relay_stream` returns a recording stream;
        when ``False`` it declines every stream, as the do-nothing observer does.
    """

    def __init__(self, *, watch_relay: bool = False) -> None:
        self.reports: list[ActivityReport] = []
        self.watch_relay = watch_relay
        self.relay_streams: list[RecordingRelayStream] = []

    def handle(self, report: ActivityReport) -> None:
        self.reports.append(report)

    def relay_stream(
        self, session_id: str, conversation_store: object
    ) -> RelayStreamObserver | None:
        if not self.watch_relay:
            return None
        stream = RecordingRelayStream(session_id)
        self.relay_streams.append(stream)
        return stream

    def named(self, name: str) -> list[ActivityReport]:
        """The recorded reports of the operation *name*, in report order."""
        return [r for r in self.reports if r.name == name]


@pytest.fixture
def activity_reports() -> Iterator[RecordingObserver]:
    """A recording observer, installed for the test."""
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    yield observer
