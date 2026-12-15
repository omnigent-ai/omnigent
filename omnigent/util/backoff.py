"""Capped exponential delays for background delivery retries."""

from __future__ import annotations

import math
import random


def retry_delay(
    attempts: int,
    *,
    base_seconds: float,
    max_seconds: float,
    rng: random.Random | None = None,
) -> float:
    """Keep the first retry prompt, then jitter exponential delays down by up to 20%."""
    if attempts <= 1:
        return base_seconds
    exponent = min(attempts - 1, math.ceil(math.log2(max_seconds / base_seconds)))
    delay = min(max_seconds, base_seconds * 2**exponent)
    return delay * (rng.uniform(0.8, 1.0) if rng is not None else random.uniform(0.8, 1.0))
