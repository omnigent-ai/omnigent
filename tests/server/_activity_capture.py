"""Capture server activity reports in tests.

``activity_reports`` installs a recording observer the way an embedding
application does, through ``install_server_activity_observer``.
``tests/server/conftest.py`` imports it, so every server test can request it,
and its autouse fixture puts the do-nothing observer back.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import NamedTuple, TypeVar

import pytest

from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import ServerActivity

ActivityT = TypeVar("ActivityT", bound=ServerActivity)


class RecordingObserver:
    """Records every activity it is handed. It has no ``takes``, so it takes everything."""

    def __init__(self) -> None:
        self.activities: list[ServerActivity] = []

    def handle(self, activity: ServerActivity) -> None:
        self.activities.append(activity)

    def of(self, activity_type: type[ActivityT]) -> list[ActivityT]:
        """The recorded activities of *activity_type*, in report order."""
        return [a for a in self.activities if isinstance(a, activity_type)]


class TakesCall(NamedTuple):
    """The arguments of one ``takes`` call."""

    activity_type: type[ServerActivity]
    observed_at: str | None = None
    session_id: str | None = None
    response_id: str | None = None


class SelectiveObserver(RecordingObserver):
    """A recording observer whose ``takes`` answers with *wants* and records each call."""

    def __init__(self, wants: Callable[[TakesCall], bool]) -> None:
        super().__init__()
        self._wants = wants
        self.takes_calls: list[TakesCall] = []

    def takes(
        self,
        activity_type: type[ServerActivity],
        *,
        observed_at: str | None = None,
        session_id: str | None = None,
        response_id: str | None = None,
    ) -> bool:
        call = TakesCall(activity_type, observed_at, session_id, response_id)
        self.takes_calls.append(call)
        return self._wants(call)


@pytest.fixture
def activity_reports() -> Iterator[RecordingObserver]:
    """A recording observer, installed for the test."""
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    yield observer
