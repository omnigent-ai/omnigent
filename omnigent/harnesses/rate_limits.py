"""Subscription windows shared by native and in-process harnesses."""

from __future__ import annotations

from typing import Literal

from typing_extensions import TypedDict


class RateLimitWindow(TypedDict, total=False):
    """Provider quota, distinct from the model's token context window."""

    used_percent: float
    resets_at: int
    window_minutes: int
    model: Literal["Opus", "Sonnet"]


def rate_limit_windows(raw: object) -> list[RateLimitWindow]:
    """Keep display fields for up to four windows, including Claude's model limits."""
    windows: list[RateLimitWindow] = []
    if not isinstance(raw, list):
        return windows
    for entry in raw[:4]:
        if not isinstance(entry, dict):
            continue
        window: RateLimitWindow = {}
        used = entry.get("used_percent")
        if isinstance(used, (int, float)) and not isinstance(used, bool) and 0 <= used <= 100:
            window["used_percent"] = used
        reset = entry.get("resets_at")
        if type(reset) is int and 0 < reset < 10**11:
            window["resets_at"] = reset
        if not window:
            continue
        minutes = entry.get("window_minutes")
        if type(minutes) is int and minutes > 0:
            window["window_minutes"] = minutes
        model = entry.get("model")
        if model == "Opus" or model == "Sonnet":
            window["model"] = model
        windows.append(window)
    return windows


def claude_rate_limits(raw: object) -> list[RateLimitWindow]:
    """Read statusLine percentages or a Claude SDK event's fractional utilization."""
    if not isinstance(raw, dict):
        return []
    windows = []
    for key in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        window = raw.get(key)
        if not isinstance(window, dict):
            continue
        minutes = 300 if key == "five_hour" else 10_080
        used = window.get("used_percentage")
        fraction = window.get("utilization")
        if (
            isinstance(fraction, (int, float))
            and not isinstance(fraction, bool)
            and 0 <= fraction <= 1
        ):
            used = fraction * 100
        windows.append(
            {
                "used_percent": used,
                "resets_at": window.get("resets_at"),
                "window_minutes": minutes,
                "model": {"seven_day_opus": "Opus", "seven_day_sonnet": "Sonnet"}.get(key),
            }
        )
    return rate_limit_windows(windows)


def codex_rate_limits(raw: object) -> list[RateLimitWindow]:
    """Read the app-server's account/rateLimits/updated snapshot."""
    if not isinstance(raw, dict):
        return []
    return rate_limit_windows(
        [
            {
                "used_percent": window.get("usedPercent"),
                "resets_at": window.get("resetsAt"),
                "window_minutes": window.get("windowDurationMins"),
            }
            for key in ("primary", "secondary")
            if isinstance(window := raw.get(key), dict)
        ]
    )
