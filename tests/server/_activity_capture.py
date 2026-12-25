"""Capture server activity reports in tests.

``activity_reports`` installs a recording observer the way an embedding
application does, through ``install_server_activity_observer``.
``tests/server/conftest.py`` imports it, so every server test can request it,
and its autouse fixture puts the do-nothing observer back.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import ActivityReport


class RecordingObserver:
    """Records every report it is handed."""

    def __init__(self) -> None:
        self.reports: list[ActivityReport] = []

    def handle(self, report: ActivityReport) -> None:
        self.reports.append(report)

    def named(self, name: str) -> list[ActivityReport]:
        """The recorded reports of the operation *name*, in report order."""
        return [r for r in self.reports if r.name == name]


@pytest.fixture
def activity_reports() -> Iterator[RecordingObserver]:
    """A recording observer, installed for the test."""
    observer = RecordingObserver()
    activity_reporting.install_server_activity_observer(observer)
    yield observer
