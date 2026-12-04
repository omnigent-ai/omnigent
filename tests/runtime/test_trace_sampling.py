"""The capped trace sampler: a share of new requests, at most N traces a second."""

from __future__ import annotations

import random
import tomllib
from importlib import import_module
from pathlib import Path

import pytest
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace.sampling import Decision, Sampler
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from omnigent.runtime import trace_sampling
from omnigent.runtime.trace_sampling import (
    CAPPED_SAMPLER_NAME,
    TRACES_PER_SECOND_ENV,
    capped_ratio_sampler,
    sampler_from_env,
)

_REPO = Path(__file__).resolve().parents[2]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _sampled(sampler: Sampler, parent: Context | None = None, trace_id: int | None = None) -> bool:
    trace_id = random.getrandbits(128) if trace_id is None else trace_id
    return sampler.should_sample(parent, trace_id, "GET /v1/sessions").decision == (
        Decision.RECORD_AND_SAMPLE
    )


def _parent(*, sampled: bool, remote: bool) -> Context:
    flags = TraceFlags(TraceFlags.SAMPLED if sampled else TraceFlags.DEFAULT)
    context = SpanContext(
        trace_id=random.getrandbits(128) or 1,
        span_id=random.getrandbits(64) or 1,
        is_remote=remote,
        trace_flags=flags,
    )
    return trace.set_span_in_context(NonRecordingSpan(context))


def test_the_ratio_traces_about_its_share_of_new_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TRACES_PER_SECOND_ENV, "0")
    random.seed(7)
    sampler = capped_ratio_sampler("0.1")
    share = sum(_sampled(sampler) for _ in range(20_000)) / 20_000
    assert 0.09 < share < 0.11


def test_the_cap_holds_under_a_burst(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TRACES_PER_SECOND_ENV, "5")
    clock = _Clock()
    sampler = capped_ratio_sampler("1", clock=clock)
    assert sum(_sampled(sampler) for _ in range(200)) == 5
    clock.now += 1.0
    assert sum(_sampled(sampler) for _ in range(200)) == 5
    clock.now += 0.2
    assert sum(_sampled(sampler) for _ in range(200)) == 1
    # Idle time refills only up to one second's worth.
    clock.now += 60.0
    assert sum(_sampled(sampler) for _ in range(200)) == 5


def test_spans_inside_a_traced_request_follow_it_whatever_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TRACES_PER_SECOND_ENV, "1")
    clock = _Clock()
    sampler = capped_ratio_sampler("1", clock=clock)
    assert _sampled(sampler)
    assert not _sampled(sampler)  # the bucket is empty now
    assert all(_sampled(sampler, _parent(sampled=True, remote=False)) for _ in range(50))
    assert not any(_sampled(sampler, _parent(sampled=False, remote=False)) for _ in range(50))


def test_a_callers_sampled_trace_is_kept_but_counts_toward_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TRACES_PER_SECOND_ENV, "3")
    clock = _Clock()
    # A ratio of 0 keeps no new traces, so only the caller's decision is left.
    sampler = capped_ratio_sampler("0", clock=clock)
    kept = [_sampled(sampler, _parent(sampled=True, remote=True)) for _ in range(10)]
    assert kept == [True] * 3 + [False] * 7
    clock.now += 10.0
    assert not any(_sampled(sampler, _parent(sampled=False, remote=True)) for _ in range(10))


@pytest.mark.parametrize(
    ("arg", "per_second", "description"),
    [
        (None, None, "Capped{TraceIdRatioBased{0.1},5/s}"),
        ("", "", "Capped{TraceIdRatioBased{0.1},5/s}"),
        ("0.25", "2.5", "Capped{TraceIdRatioBased{0.25},2.5/s}"),
        ("not a number", "lots", "Capped{TraceIdRatioBased{0.1},5/s}"),
        ("3", "-1", "root:TraceIdRatioBased{1.0}"),
        ("0.5", "0", "root:TraceIdRatioBased{0.5}"),
    ],
)
def test_settings_fall_back_to_safe_values(
    monkeypatch: pytest.MonkeyPatch, arg: str | None, per_second: str | None, description: str
) -> None:
    if per_second is None:
        monkeypatch.delenv(TRACES_PER_SECOND_ENV, raising=False)
    else:
        monkeypatch.setenv(TRACES_PER_SECOND_ENV, per_second)
    got = capped_ratio_sampler(arg).get_description()
    assert description in got
    if per_second in {"0", "-1"}:
        assert "Capped" not in got


@pytest.mark.parametrize("name", [None, "always_on", "parentbased_traceidratio"])
def test_other_sampler_names_are_left_to_the_sdk(
    monkeypatch: pytest.MonkeyPatch, name: str | None
) -> None:
    if name is None:
        monkeypatch.delenv("OTEL_TRACES_SAMPLER", raising=False)
    else:
        monkeypatch.setenv("OTEL_TRACES_SAMPLER", name)
    assert sampler_from_env() is None


def test_the_capped_name_reads_its_ratio_from_the_sampler_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", f" {CAPPED_SAMPLER_NAME.upper()} ")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.2")
    monkeypatch.delenv(TRACES_PER_SECOND_ENV, raising=False)
    sampler = sampler_from_env()
    assert sampler is not None
    assert "Capped{TraceIdRatioBased{0.2},5/s}" in sampler.get_description()


def test_the_entry_point_names_the_factory() -> None:
    project = tomllib.loads((_REPO / "pyproject.toml").read_text())["project"]
    target = project["entry-points"]["opentelemetry_traces_sampler"][CAPPED_SAMPLER_NAME]
    module_name, _, attribute = target.partition(":")
    factory = getattr(import_module(module_name), attribute)
    assert factory is trace_sampling.capped_ratio_sampler
    assert isinstance(factory("0.1"), Sampler)
