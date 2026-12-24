"""Capture server activity reports in tests.

``activity_reports`` installs a recording observer the way an embedding
application does, through ``install_server_activity_observer``.
``tests/server/conftest.py`` imports it, so every server test can request it,
and its autouse fixture puts the do-nothing observer back.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, TypeVar

import pytest

from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import RelayStreamObserver, ServerActivity

ActivityT = TypeVar("ActivityT", bound=ServerActivity)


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

    async def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        self.turn_ends.append((event, response_id))


class RecordingObserver:
    """Records every activity it is handed, and every relayed stream it is offered.

    :param watch_relay: Whether :meth:`relay_stream` returns a recording stream;
        when ``False`` it declines every stream, as the do-nothing observer does.
    """

    def __init__(self, *, watch_relay: bool = False) -> None:
        self.activities: list[ServerActivity] = []
        self.watch_relay = watch_relay
        self.relay_streams: list[RecordingRelayStream] = []

    async def handle(self, activity: ServerActivity) -> None:
        self.activities.append(activity)

    def relay_stream(
        self, session_id: str, conversation_store: object
    ) -> RelayStreamObserver | None:
        if not self.watch_relay:
            return None
        stream = RecordingRelayStream(session_id)
        self.relay_streams.append(stream)
        return stream

    def of(self, activity_type: type[ActivityT]) -> list[ActivityT]:
        """The recorded activities of *activity_type*, in report order."""
        return [a for a in self.activities if isinstance(a, activity_type)]


@pytest.fixture
def activity_reports() -> Iterator[RecordingObserver]:
    """A recording observer, installed for the test."""
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    yield observer
