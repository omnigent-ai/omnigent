"""A project's setting that batches routine ticket turns for its roles into one digest.

``config["role_wake_digest"] = {"minutes": 12}`` holds the turns an agent's ticket
activity sends a role (an agent's @mention, and Review handoffs and replies) and
delivers them together once the oldest has waited that long. A person's comment or
@mention, an answer to an open ask, a sign-off and a direct session message still
wake the role at once, and take any held turns along. ``"lead": true`` also stretches
the Lead's own routine digest to the same interval; otherwise the Lead is unchanged.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any

CONFIG_KEY = "role_wake_digest"
# Out-of-range minutes are clamped; 10 to 15 is the intended setting.
MIN_MINUTES = 1.0
MAX_MINUTES = 60.0


@dataclass(frozen=True)
class RoleWakeDigest:
    """How long a role's routine turns wait, and whether the Lead's digest waits as long.

    :param seconds: The hold, e.g. ``720.0`` for 12 minutes.
    :param lead: Whether the Lead's routine digest also uses this interval.
    """

    seconds: float
    lead: bool = False


def role_wake_digest(config: dict[str, Any] | None) -> RoleWakeDigest | None:
    """The project's digest setting, or ``None`` when it is unset, off or invalid."""
    raw = (config or {}).get(CONFIG_KEY)
    if not isinstance(raw, dict):
        return None
    minutes = raw.get("minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, int | float):
        return None
    if not math.isfinite(minutes) or minutes <= 0:
        return None
    minutes = min(MAX_MINUTES, max(MIN_MINUTES, float(minutes)))
    return RoleWakeDigest(seconds=minutes * 60, lead=raw.get("lead") is True)


def digest_stable_id(stable_ids: list[str]) -> str:
    """One held turn keeps its ID; several hash to one, so a retried digest dedupes."""
    if len(stable_ids) == 1:
        return stable_ids[0]
    joined = ",".join(sorted(stable_ids))
    return hashlib.sha256(f"role-digest:{joined}".encode()).hexdigest()[:32]


def held_turns_message(texts: list[str]) -> str:
    """One turn carrying every held update in full, oldest first."""
    if len(texts) == 1:
        return texts[0]
    count = len(texts)
    parts = [
        f"Ticket update digest: {count} routine updates for you, held by this project's "
        "wake digest setting and delivered together. Each is below in full, oldest first; "
        "handle each as if it had arrived on its own."
    ]
    parts += [f"--- {index} of {count} ---\n{text}" for index, text in enumerate(texts, 1)]
    return "\n\n".join(parts)
