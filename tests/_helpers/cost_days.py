"""UTC days for per-user cost budgets that span several days."""

from datetime import date, timedelta

import pytest


def earlier_day_in_period(today: date, days_before: int = 2) -> tuple[str, date]:
    """Return a multi-day budget period and a day *days_before* today that it still covers.

    :param today: The current UTC day, e.g. ``date(2026, 12, 30)``.
    :param days_before: How far back the earlier day is, e.g. ``2``.
    :returns: ``(period, earlier_day)``, e.g. ``("month", date(2026, 12, 28))``.
    """
    earlier = today - timedelta(days=days_before)
    for period, start in (
        ("month", today.replace(day=1)),
        ("week", today - timedelta(days=today.weekday())),
        ("year", today.replace(month=1, day=1)),
    ):
        if start <= earlier:
            return period, earlier
    pytest.skip(f"no week, month or year budget period covers both {earlier} and {today}")
