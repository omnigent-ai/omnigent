"""The capped trace sampler: a share of new requests, at most N traces a second."""

from __future__ import annotations

import random
import tomllib
from importlib import import_module
from pathlib import Path

import pytest
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, Decision, Sampler
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from omnigent.runtime import trace_sampling
from omnigent.runtime.trace_sampling import (
    APP_NAME_ENV,
    APP_SAMPLER_OVERRIDE_ENV,
    CAPPED_SAMPLER_NAME,
    TRACES_PER_SECOND_ENV,
    app_sampler_override,
    apply_app_sampler_override,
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


_APP_CAPPED = "Capped{TraceIdRatioBased{0.1},5/s}"


@pytest.mark.parametrize(
    ("app_name", "sampler_name", "override", "forced"),
    [
        # The Databricks app with a trace-everything config gets the capped sampler.
        ("zz-app", "always_on", None, True),
        ("zz-app", " ALWAYS_ON ", None, True),
        ("zz-app", "parentbased_always_on", None, True),
        ("zz-app", None, None, True),
        ("zz-app", "always_on", "on", True),
        # The escape hatch keeps the config.
        ("zz-app", "always_on", "off", False),
        ("zz-app", "always_on", " 0 ", False),
        ("zz-app", "always_on", "FALSE", False),
        # Any other configured sampler is a deliberate choice.
        ("zz-app", CAPPED_SAMPLER_NAME, None, False),
        ("zz-app", "parentbased_traceidratio", None, False),
        ("zz-app", "always_off", None, False),
        # Local and test servers aren't Databricks apps.
        (None, "always_on", None, False),
        ("  ", "always_on", None, False),
    ],
)
def test_only_a_databricks_app_that_traces_everything_is_overridden(
    monkeypatch: pytest.MonkeyPatch,
    app_name: str | None,
    sampler_name: str | None,
    override: str | None,
    forced: bool,
) -> None:
    monkeypatch.setenv(TRACES_PER_SECOND_ENV, "50")  # the override's own cap wins
    environ = {
        key: value
        for key, value in {
            APP_NAME_ENV: app_name,
            "OTEL_TRACES_SAMPLER": sampler_name,
            "OTEL_TRACES_SAMPLER_ARG": "1.0",
            APP_SAMPLER_OVERRIDE_ENV: override,
        }.items()
        if value is not None
    }
    sampler = app_sampler_override(environ)
    if not forced:
        assert sampler is None
        return
    assert sampler is not None
    assert _APP_CAPPED in sampler.get_description()


def test_the_hook_swaps_the_provider_sampler_for_every_tracer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = TracerProvider(sampler=ALWAYS_ON)
    earlier = provider.get_tracer("made.before.the.hook")
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    monkeypatch.delenv(APP_NAME_ENV, raising=False)
    apply_app_sampler_override()
    assert provider.sampler is ALWAYS_ON

    monkeypatch.setenv(APP_NAME_ENV, "zz-app")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.delenv(APP_SAMPLER_OVERRIDE_ENV, raising=False)
    apply_app_sampler_override()
    later = provider.get_tracer("made.after.the.hook")
    for sampler in (provider.sampler, earlier.sampler, later.sampler):
        assert _APP_CAPPED in sampler.get_description()

    # Without an SDK provider (tracing off) there is nothing to change.
    monkeypatch.setattr(trace, "get_tracer_provider", trace.ProxyTracerProvider)
    apply_app_sampler_override()


def test_a_failing_hook_never_stops_instrumentation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_environ: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(trace_sampling, "app_sampler_override", broken)
    apply_app_sampler_override()
    assert "Couldn't apply the app's trace sampler override" in caplog.text


def test_the_pre_instrument_entry_point_names_the_hook() -> None:
    project = tomllib.loads((_REPO / "pyproject.toml").read_text())["project"]
    hooks = project["entry-points"]["opentelemetry_pre_instrument"]
    module_name, _, attribute = hooks["omnigent_app_trace_sampler"].partition(":")
    assert getattr(import_module(module_name), attribute) is apply_app_sampler_override
