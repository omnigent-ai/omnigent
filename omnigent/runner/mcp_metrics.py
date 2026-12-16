"""Bounded outcomes for runner-owned MCP connection attempts."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal, Protocol

from opentelemetry import metrics as otel_metrics
from opentelemetry.util.types import Attributes

from omnigent.runtime.telemetry import telemetry_guarded

CONNECTION_ATTEMPTS_METRIC_NAME = "omnigent.runner.mcp.connection.attempts"
ConnectionOutcome = Literal["success", "error", "cancelled"]


class _CounterLike(Protocol):
    """Subset of the OpenTelemetry counter API used for connection outcomes."""

    def add(self, amount: int | float, attributes: Attributes = None) -> None:
        """Record one completed attempt with bounded attributes."""


@lru_cache(maxsize=1)
def _connection_attempts() -> _CounterLike:
    """Create instruments lazily after telemetry has been enabled."""
    return otel_metrics.get_meter("omnigent.runner.mcp").create_counter(
        CONNECTION_ATTEMPTS_METRIC_NAME,
        unit="{attempt}",
        description="Completed runner MCP connection attempts, including cancellations.",
    )


@telemetry_guarded
def record_connection_outcome(
    transport: Literal["http", "stdio", "registry"], outcome: ConnectionOutcome
) -> None:
    """Count transport attempts; pooled reads and individual internal retries are excluded."""
    _connection_attempts().add(1, attributes={"mcp.transport": transport, "outcome": outcome})
