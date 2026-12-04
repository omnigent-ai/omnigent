"""Trace sampling: a fixed share of requests, capped at a number of traces per second.

Set ``OTEL_TRACES_SAMPLER=parentbased_traceidratio_capped`` to trace the share of
new requests given by ``OTEL_TRACES_SAMPLER_ARG`` (default 0.1), and at most
``OMNIGENT_TRACES_PER_SECOND`` traces a second (default 5; 0 removes the cap).
Spans inside a traced request are always kept with it, so the cap counts whole
traces. A caller's own sampling decision is honoured, but traces it starts count
toward the same cap. Any other ``OTEL_TRACES_SAMPLER`` value keeps the SDK's own
handling.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence

from opentelemetry.context import Context
from opentelemetry.sdk.trace.sampling import (
    ALWAYS_OFF,
    ALWAYS_ON,
    Decision,
    ParentBased,
    Sampler,
    SamplingResult,
    TraceIdRatioBased,
)
from opentelemetry.trace import Link, SpanKind
from opentelemetry.trace.span import TraceState
from opentelemetry.util.types import Attributes

_logger = logging.getLogger(__name__)

CAPPED_SAMPLER_NAME = "parentbased_traceidratio_capped"
TRACES_PER_SECOND_ENV = "OMNIGENT_TRACES_PER_SECOND"
DEFAULT_TRACE_RATIO = 0.1
DEFAULT_TRACES_PER_SECOND = 5.0

# Branch-only override of the Databricks app's deploy config, which still traces every
# request. Remove it once that config names the capped sampler itself.
APP_NAME_ENV = "DATABRICKS_APP_NAME"
APP_SAMPLER_OVERRIDE_ENV = "OMNIGENT_APP_TRACE_SAMPLER_OVERRIDE"
APP_TRACE_RATIO = 0.1
APP_TRACES_PER_SECOND = 5.0
_TRACE_EVERYTHING_SAMPLERS = frozenset({"", "always_on", "parentbased_always_on"})
_OFF_VALUES = frozenset({"0", "off", "false", "no"})


class TokenBucket:
    """Allows ``rate`` takes a second on average, and bursts of up to ``rate``."""

    def __init__(self, rate: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._rate = rate
        self._capacity = max(1.0, rate)
        self._tokens = self._capacity
        self._clock = clock
        self._last = clock()
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = self._clock()
            self._tokens = min(self._capacity, self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens < 1.0:
                return False
            self._tokens -= 1.0
            return True


class CappedSampler(Sampler):
    """Keeps what ``delegate`` keeps, but no more traces than ``bucket`` allows."""

    def __init__(self, delegate: Sampler, bucket: TokenBucket, rate: float) -> None:
        self._delegate = delegate
        self._bucket = bucket
        self._rate = rate

    def should_sample(
        self,
        parent_context: Context | None,
        trace_id: int,
        name: str,
        kind: SpanKind | None = None,
        attributes: Attributes = None,
        links: Sequence[Link] | None = None,
        trace_state: TraceState | None = None,
    ) -> SamplingResult:
        result = self._delegate.should_sample(
            parent_context, trace_id, name, kind, attributes, links, trace_state
        )
        if result.decision != Decision.RECORD_AND_SAMPLE or self._bucket.take():
            return result
        return SamplingResult(Decision.DROP, None, result.trace_state)

    def get_description(self) -> str:
        return f"Capped{{{self._delegate.get_description()},{self._rate:g}/s}}"


def _parse_ratio(arg: str | float | None) -> float:
    if arg is None or (isinstance(arg, str) and not arg.strip()):
        return DEFAULT_TRACE_RATIO
    try:
        ratio = float(arg)
    except ValueError:
        _logger.warning("Ignoring trace ratio %r: not a number", arg)
        return DEFAULT_TRACE_RATIO
    return min(1.0, max(0.0, ratio))


def _traces_per_second() -> float:
    raw = os.environ.get(TRACES_PER_SECOND_ENV, "").strip()
    if not raw:
        return DEFAULT_TRACES_PER_SECOND
    try:
        return max(0.0, float(raw))
    except ValueError:
        _logger.warning("Ignoring %s=%r: not a number", TRACES_PER_SECOND_ENV, raw)
        return DEFAULT_TRACES_PER_SECOND


def capped_ratio_sampler(
    arg: str | float | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    traces_per_second: float | None = None,
) -> Sampler:
    """The ``parentbased_traceidratio_capped`` sampler; ``arg`` is the share to trace.

    The cap is *traces_per_second* when given, else ``OMNIGENT_TRACES_PER_SECOND``.
    """
    ratio = _parse_ratio(arg)
    rate = _traces_per_second() if traces_per_second is None else max(0.0, traces_per_second)
    root: Sampler = TraceIdRatioBased(ratio)
    remote_sampled: Sampler = ALWAYS_ON
    if rate > 0:
        bucket = TokenBucket(rate, clock)
        root = CappedSampler(root, bucket, rate)
        remote_sampled = CappedSampler(ALWAYS_ON, bucket, rate)
    return ParentBased(
        root=root,
        remote_parent_sampled=remote_sampled,
        remote_parent_not_sampled=ALWAYS_OFF,
        local_parent_sampled=ALWAYS_ON,
        local_parent_not_sampled=ALWAYS_OFF,
    )


def sampler_from_env() -> Sampler | None:
    """The configured capped sampler, or ``None`` to leave sampling to the SDK."""
    name = os.environ.get("OTEL_TRACES_SAMPLER", "").strip().lower()
    if name != CAPPED_SAMPLER_NAME:
        return None
    return capped_ratio_sampler(os.environ.get("OTEL_TRACES_SAMPLER_ARG"))


def app_sampler_override(environ: Mapping[str, str]) -> Sampler | None:
    """The sampler forced on the Databricks app, or ``None`` to keep the configured one.

    Only a Databricks app whose config traces every request gets it; any other sampler
    is a deliberate choice. ``OMNIGENT_APP_TRACE_SAMPLER_OVERRIDE=off`` keeps the config.
    """
    if not environ.get(APP_NAME_ENV, "").strip():
        return None
    if environ.get(APP_SAMPLER_OVERRIDE_ENV, "").strip().lower() in _OFF_VALUES:
        return None
    if environ.get("OTEL_TRACES_SAMPLER", "").strip().lower() not in _TRACE_EVERYTHING_SAMPLERS:
        return None
    return capped_ratio_sampler(APP_TRACE_RATIO, traces_per_second=APP_TRACES_PER_SECOND)


def apply_app_sampler_override() -> None:
    """``opentelemetry_pre_instrument`` hook: set the app's sampler before tracers exist.

    ``opentelemetry-instrument`` builds the tracer provider from the environment, then
    runs these hooks, then instruments libraries. Each tracer copies the provider's
    sampler when it's made, so this is the last point where one change covers them all.
    """
    try:
        _apply_app_sampler_override()
    except Exception:
        # An error here would make opentelemetry-instrument skip every instrumentor.
        _logger.warning("Couldn't apply the app's trace sampler override", exc_info=True)


def _apply_app_sampler_override() -> None:
    sampler = app_sampler_override(os.environ)
    if sampler is None:
        return
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        return
    provider.sampler = sampler
    # A tracer made before this hook keeps its own copy.
    for tracer in list(getattr(provider, "_tracers", {}).values()):
        tracer.sampler = sampler
    # A warning, so the override shows in the app log before logging is configured.
    _logger.warning(
        "Tracing %g of requests, at most %g a second, over the deploy's %r sampler; "
        "set %s=off to keep it",
        APP_TRACE_RATIO,
        APP_TRACES_PER_SECOND,
        os.environ.get("OTEL_TRACES_SAMPLER", ""),
        APP_SAMPLER_OVERRIDE_ENV,
    )
