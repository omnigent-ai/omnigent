"""Pin the UTC day for tests whose behavior spans several days."""

from datetime import UTC, date, datetime

import pytest


def freeze_utc_day(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    """Pin ``omnigent.db.utils.now_epoch`` to noon UTC on *day*.

    Affects callers that import ``now_epoch`` when called, such as per-user
    cost filing, cost-budget seeding and approval recording.

    :param monkeypatch: The test's ``monkeypatch`` fixture.
    :param day: The UTC day to report, e.g. ``date(2026, 8, 26)``.
    """
    import omnigent.db.utils as db_utils

    noon = int(datetime(day.year, day.month, day.day, 12, tzinfo=UTC).timestamp())
    monkeypatch.setattr(db_utils, "now_epoch", lambda: noon)
