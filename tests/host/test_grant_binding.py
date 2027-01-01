"""Local binding scenarios over the real grant gate and a contract test provider."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction

import pytest

from omnigent.host.grant_binding import (
    MAX_WITHDRAWAL_IDS,
    ClockReading,
    GrantBindingError,
    LaunchClock,
    LaunchGrantAdapter,
    LocalGrantTarget,
)
from omnigent.host.network_control import (
    NetworkControlCapabilities,
    change_confirmed,
)
from omnigent.inner.egress.grants import SandboxNetworkGrants
from omnigent.inner.egress.rules import parse_rule
from omnigent.planes.grant_decisions import HttpCapability, LaunchIdentity, NamedTcpCapability
from omnigent.planes.grant_operations import (
    MAX_REQUEST_IDS,
    GrantDestination,
    GrantKey,
    NetworkIntent,
)
from tests.host.test_network_control import HTTP, LAUNCH, TCP, FakeProvider

WALL = datetime(2026, 1, 1, tzinfo=UTC)


class LocalProvider(FakeProvider):
    """Extend the nearest scenario with per-launch routing and explicit faults.

    The grant CAS/expiry is real. Effective traffic evidence is simulated; this
    fixture does not establish live stream closure for a production provider.
    """

    def __init__(self, destination, launch=LAUNCH):
        super().__init__()
        self.launch = launch
        self.grants = SandboxNetworkGrants(
            {(destination.host, destination.port)}, max_duration=60, clock=lambda: self.now
        )
        self.changes = []
        self.mode = "normal"
        self.overlap = None
        self.after_change = None

    def capabilities(self, launch):
        assert launch == self.launch
        return NetworkControlCapabilities(http=True, named_tcp=True)

    def inspect(self, launch, destination):
        observed = replace(super().inspect(launch, destination), launch=self.launch)
        if self.overlap is not None and observed.remaining_access == "none":
            observed = replace(
                observed, remaining_access="independent", effective_expires_at=self.overlap
            )
        if self.mode == "unknown":
            return replace(observed, remaining_access="unknown")
        if self.mode == "stale":
            return replace(observed, observed_at=self.now - 1)
        return observed

    def change(self, change):
        self.changes.append(change)
        observed = super().change(change)
        if self.after_change:
            self.after_change()
        if self.mode == "timeout_after":
            raise TimeoutError
        return observed


@dataclass
class Scenario:
    adapter: LaunchGrantAdapter
    provider: LocalProvider
    intent: NetworkIntent
    target: LocalGrantTarget
    clock: LaunchClock
    reading: ClockReading

    def advance(self, seconds):
        self.provider.now += seconds
        self.reading = ClockReading(
            self.reading.wall + timedelta(seconds=seconds), self.provider.now
        )


def _scenario(destination):
    capability = (
        HttpCapability((parse_rule("GET api.example.test:443/items/**"),))
        if destination == HTTP
        else NamedTcpCapability(destination)
    )
    provider = LocalProvider(destination)
    key = GrantKey(0, "project", "grant")
    target = LocalGrantTarget(
        key,
        GrantDestination(
            LaunchIdentity("sandbox-launch", "generation-1"), LAUNCH, destination, capability
        ),
        "sandbox",
        provider.grants.inspect(destination.host, destination.port).generation,
        60,
    )
    correlation = LaunchClock(ClockReading(WALL, 100.0), 0.25, 160.0, project_clock_bound_us=0)
    intent = NetworkIntent(
        key, "approve", "request", target.destination, 0, WALL + timedelta(seconds=30)
    )
    result = Scenario(None, provider, intent, target, correlation, correlation.anchor)
    result.adapter = LaunchGrantAdapter(target, provider, correlation, lambda: result.reading)
    return result


@pytest.fixture
def scenario():
    return _scenario(HTTP)


@pytest.fixture
def clock_scenario():
    return _scenario(HTTP)


def apply(scenario, intent=None):
    intent = intent or scenario.intent
    return scenario.adapter.apply_sandbox_network_change(intent, scenario.adapter.bind(intent))


def test_delayed_duplicate_and_lost_reply_preserve_original_deadline(scenario):
    scenario.advance(10)
    binding = scenario.adapter.bind(scenario.intent)
    assert binding.change.expires_at == pytest.approx(129.75)
    scenario.provider.mode = "timeout_after"
    assert apply(scenario) is None
    scenario.advance(5)
    scenario.provider.mode = "normal"
    observed = apply(scenario)
    assert change_confirmed(binding.change, observed)
    assert len(scenario.provider.changes) == 1
    assert scenario.adapter.bind(replace(scenario.intent)) == binding
    assert observed.grant.expires_at == binding.change.expires_at
    assert observed.grant.expires_at - scenario.provider.now < 15
    expiry = scenario.adapter.export_observation_interval(
        scenario.intent, binding, observed
    ).expires_at_us
    scenario.advance(1)
    duplicate = apply(scenario)
    assert duplicate.grant.expires_at == binding.change.expires_at
    assert (
        scenario.adapter.export_observation_interval(
            scenario.intent, binding, duplicate
        ).expires_at_us
        == expiry
    )
    scenario.advance(14)
    with pytest.raises(GrantBindingError, match="expired_grant"):
        apply(scenario)
    destination = scenario.intent.destination.destination
    assert not scenario.provider.grants.allows(destination.host, destination.port)
    assert len(scenario.provider.changes) == 1


def test_first_delivery_after_expiry_never_reaches_provider(scenario):
    scenario.advance(30)
    with pytest.raises(GrantBindingError, match="expired_grant"):
        apply(scenario)
    assert not scenario.provider.changes


@pytest.mark.parametrize(
    "fault", ["wall_back", "wall_forward", "monotonic_back", "nan", "expired", "exception"]
)
def test_clock_errors_fence_grants_but_preserve_withdrawal_identity(scenario, fault):
    binding = scenario.adapter.bind(scenario.intent)
    if fault == "wall_back":
        scenario.reading = replace(scenario.reading, wall=WALL - timedelta(seconds=1))
    elif fault == "wall_forward":
        scenario.reading = replace(scenario.reading, wall=WALL + timedelta(seconds=1))
    elif fault == "monotonic_back":
        scenario.reading = replace(scenario.reading, monotonic=99.0)
    elif fault == "nan":
        scenario.reading = replace(scenario.reading, monotonic=float("nan"))
    elif fault == "expired":
        scenario.advance(60)
    else:

        def broken_clock():
            raise RuntimeError("clock unavailable")

        scenario.adapter = LaunchGrantAdapter(
            scenario.target, scenario.provider, scenario.clock, broken_clock
        )
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        scenario.adapter.apply_sandbox_network_change(scenario.intent, binding)
    scenario.reading = scenario.clock.anchor
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        scenario.adapter.bind(scenario.intent)
    assert not scenario.provider.changes
    assert bool(scenario.adapter._bindings) == (fault != "exception")
    withdrawal = replace(scenario.intent, operation_id="withdraw", expires_at=None)
    assert scenario.adapter.bind(withdrawal).change.expires_at is None


@pytest.mark.parametrize("fault", ["naive", "skew", "infinite", "expired"])
def test_unsafe_correlation_is_refused(scenario, fault):
    clock = scenario.clock
    if fault == "naive":
        clock = replace(clock, anchor=replace(clock.anchor, wall=WALL.replace(tzinfo=None)))
    elif fault == "skew":
        clock = replace(clock, max_skew=-1)
    elif fault == "infinite":
        clock = replace(clock, max_skew=float("inf"))
    else:
        clock = replace(clock, valid_until=100)
    with pytest.raises(GrantBindingError, match="unsafe_clock_correlation"):
        LaunchGrantAdapter(scenario.target, scenario.provider, clock, lambda: scenario.reading)


def test_skew_budget_and_backward_correction_cannot_extend_a_retry(scenario):
    binding = scenario.adapter.bind(scenario.intent)
    scenario.advance(10)
    scenario.reading = replace(
        scenario.reading, wall=scenario.reading.wall - timedelta(seconds=0.2)
    )
    assert scenario.adapter.bind(scenario.intent) == binding
    assert binding.change.expires_at <= 130 - scenario.clock.max_skew
    assert apply(scenario) is not None


@pytest.mark.parametrize(
    "fault",
    [
        "workspace",
        "project",
        "grant",
        "host",
        "runner",
        "session",
        "sandbox",
        "generation",
        "capability",
        "transport",
        "destination",
    ],
)
def test_command_must_match_trusted_target(scenario, fault):
    intent = scenario.intent
    target = intent.destination
    if fault in ("workspace", "project", "grant"):
        field = {"workspace": "workspace_id", "project": "project_id", "grant": "grant_id"}[fault]
        intent = replace(
            intent, key=replace(intent.key, **{field: 1 if fault == "workspace" else "other"})
        )
    elif fault in ("host", "runner", "session"):
        target = replace(
            target, host_launch=replace(target.host_launch, **{f"{fault}_id": "other"})
        )
    elif fault in ("sandbox", "generation"):
        target = replace(
            target,
            launch=replace(
                target.launch, **{"launch_id" if fault == "sandbox" else "generation": "other"}
            ),
        )
    elif fault == "capability":
        capability = target.capability
        capability = (
            HttpCapability((parse_rule("POST api.example.test:443/items/**"),))
            if isinstance(capability, HttpCapability)
            else NamedTcpCapability(replace(TCP, name="other"))
        )
        target = replace(target, capability=capability)
    elif fault == "transport":
        target = replace(
            target,
            capability=NamedTcpCapability(TCP)
            if isinstance(target.capability, HttpCapability)
            else HttpCapability(()),
        )
    else:
        target = replace(
            target, destination=replace(target.destination, host="other.example.test")
        )
    with pytest.raises(GrantBindingError, match="target_mismatch"):
        apply(scenario, replace(intent, destination=target))
    assert not scenario.provider.changes


def test_supplied_binding_cannot_choose_generation_or_deadline(scenario):
    class EqualGeneration:
        def __eq__(self, other):
            return True

    trusted = scenario.adapter.bind(scenario.intent)
    for change in (
        replace(trusted.change, generation=object()),
        replace(trusted.change, generation=EqualGeneration()),
        replace(trusted.change, expires_at=150),
        replace(trusted.change, expected_version=1),
    ):
        with pytest.raises(GrantBindingError, match="unverified_binding"):
            scenario.adapter.apply_sandbox_network_change(
                scenario.intent, replace(trusted, change=change)
            )
    assert trusted.bound_expires_at < scenario.intent.expires_at
    forged = replace(trusted, bound_expires_at=scenario.intent.expires_at)
    with pytest.raises(GrantBindingError, match="unverified_binding"):
        scenario.adapter.inspect_sandbox_network_change(scenario.intent, forged)
    with pytest.raises(GrantBindingError, match="unverified_binding"):
        scenario.adapter.apply_sandbox_network_change(scenario.intent, forged)
    assert not scenario.provider.changes


def test_conflicting_duplicate_and_stale_version_do_not_mutate(scenario):
    binding = scenario.adapter.bind(scenario.intent)
    with pytest.raises(GrantBindingError, match="conflicting_command"):
        scenario.adapter.bind(replace(scenario.intent, expires_at=WALL + timedelta(seconds=31)))
    assert (
        apply(
            scenario,
            replace(
                scenario.intent, operation_id="future", request_id="future", expected_version=4
            ),
        )
        is None
    )
    assert (
        scenario.provider.grants.inspect(
            scenario.intent.destination.destination.host,
            scenario.intent.destination.destination.port,
        ).version
        == 0
    )
    assert apply(scenario) is not None
    stale = replace(
        scenario.intent,
        operation_id="stale",
        request_id="stale",
        expires_at=WALL + timedelta(seconds=29),
    )
    assert apply(scenario, stale) is None
    assert scenario.provider.changes[1] == binding.change
    assert (
        scenario.provider.grants.inspect(
            binding.change.destination.host, binding.change.destination.port
        ).version
        == 1
    )


def test_reordered_revoke_fences_delayed_grant(scenario):
    scenario.adapter.bind(scenario.intent)
    revoke = replace(scenario.intent, operation_id="revoke", expires_at=None, expected_version=1)
    assert apply(scenario, revoke) is None
    with pytest.raises(GrantBindingError, match="terminal_binding"):
        apply(scenario)
    assert len(scenario.provider.changes) == 1


def test_revoke_then_old_retry_cannot_restore_access(scenario):
    assert apply(scenario) is not None
    revoke = replace(scenario.intent, operation_id="revoke", expires_at=None, expected_version=1)
    observed = apply(scenario, revoke)
    assert observed.remaining_access == "none" and observed.affected_traffic_stopped
    with pytest.raises(GrantBindingError, match="terminal_binding"):
        apply(scenario)
    assert len(scenario.provider.changes) == 2


def test_two_sessions_and_replacement_have_distinct_generations(scenario):
    binding = scenario.adapter.bind(scenario.intent)
    destination = scenario.intent.destination.destination
    other_launch = replace(LAUNCH, session_id="other-session", runner_id="other-runner")
    provider = LocalProvider(destination, other_launch)
    target = replace(
        scenario.target,
        destination=replace(
            scenario.target.destination,
            host_launch=other_launch,
            launch=LaunchIdentity("other-launch", "generation-2"),
        ),
        sandbox_id="other-sandbox",
        generation=provider.grants.inspect(destination.host, destination.port).generation,
    )
    adapter = LaunchGrantAdapter(target, provider, scenario.clock, lambda: scenario.reading)
    with pytest.raises(GrantBindingError, match="target_mismatch"):
        adapter.apply_sandbox_network_change(scenario.intent, binding)
    assert not provider.changes
    assert apply(scenario) is not None
    other_intent = replace(scenario.intent, destination=target.destination)
    other_binding = adapter.bind(other_intent)
    assert adapter.apply_sandbox_network_change(other_intent, other_binding) is not None
    assert not change_confirmed(binding.change, provider.inspect(other_launch, destination))
    scenario.adapter.retire()
    with pytest.raises(GrantBindingError, match="retired_binding"):
        apply(scenario)
    assert adapter.bind(other_intent).change.generation is target.generation
    assert provider.grants.allows(destination.host, destination.port)
    assert not scenario.adapter._bindings


def test_provider_generation_replacement_retires_binding(scenario):
    destination = scenario.intent.destination.destination
    scenario.provider.grants = SandboxNetworkGrants(
        {(destination.host, destination.port)},
        max_duration=60,
        clock=lambda: scenario.provider.now,
    )
    assert apply(scenario) is None
    with pytest.raises(GrantBindingError, match="retired_binding"):
        apply(scenario)
    assert len(scenario.provider.changes) == 1
    assert scenario.provider.grants.inspect(destination.host, destination.port).version == 0


@pytest.mark.parametrize(
    "fault", ["absent", "unsupported", "unimplemented", "lost_before", "unknown", "stale"]
)
def test_old_or_ambiguous_provider_does_not_confirm(scenario, monkeypatch, fault):
    if fault == "absent":
        scenario.adapter = LaunchGrantAdapter(
            scenario.target, object(), scenario.clock, lambda: scenario.reading
        )
    elif fault == "unsupported":
        monkeypatch.setattr(
            scenario.provider, "capabilities", lambda launch: NetworkControlCapabilities()
        )
    elif fault == "unimplemented":

        def unimplemented(launch):
            raise NotImplementedError

        monkeypatch.setattr(scenario.provider, "capabilities", unimplemented)
    elif fault == "lost_before":
        scenario.provider.acknowledgement = "lost_before"
    else:
        scenario.provider.mode = fault
    assert apply(scenario) is None
    if fault == "absent":
        assert (
            scenario.adapter.inspect_sandbox_network_change(
                scenario.intent, scenario.adapter.bind(scenario.intent)
            )
            is None
        )
    if fault not in ("lost_before", "unknown", "stale"):
        assert not scenario.provider.changes


def test_expiry_during_provider_change_never_confirms(scenario):
    scenario.provider.after_change = lambda: scenario.advance(30)
    assert apply(scenario) is None
    assert len(scenario.provider.changes) == 1


@pytest.mark.parametrize("baseline", [False, True])
def test_temporary_overlap_and_independent_baseline_remain_distinct(scenario, baseline):
    assert apply(scenario) is not None
    scenario.provider.independent = baseline
    scenario.provider.overlap = None if baseline else 140.0
    revoke = replace(scenario.intent, operation_id="revoke", expected_version=1, expires_at=None)
    observed = apply(scenario, revoke)
    if baseline:
        assert observed.remaining_access == "independent"
        assert observed.effective_expires_at is None
    else:
        assert observed is None
        assert (
            scenario.provider.inspect(
                LAUNCH, scenario.intent.destination.destination
            ).effective_expires_at
            == 140
        )


def test_request_history_is_bounded_and_reserves_revocation(scenario):
    for index in range(MAX_REQUEST_IDS):
        scenario.adapter.bind(
            replace(
                scenario.intent, operation_id=f"approve-{index}", request_id=f"request-{index}"
            )
        )
    with pytest.raises(GrantBindingError, match="request_history_full_or_reused"):
        scenario.adapter.bind(scenario.intent)
    revoke = replace(scenario.intent, operation_id="revoke", expires_at=None)
    assert scenario.adapter.bind(revoke).change.expires_at is None
    assert len(scenario.adapter._bindings) == MAX_REQUEST_IDS + 1
    scenario.advance(60)
    assert scenario.adapter.bind(revoke).change.expires_at is None
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        scenario.adapter.bind(scenario.intent)
    scenario.adapter.retire()
    assert not scenario.adapter._bindings


@pytest.mark.parametrize(
    "fault", ["naive", "too_late", "bad_version", "long_id", "reused_request"]
)
def test_invalid_commands_do_not_consume_history(scenario, fault):
    intent = scenario.intent
    if fault == "naive":
        intent = replace(intent, expires_at=intent.expires_at.replace(tzinfo=None))
    elif fault == "too_late":
        intent = replace(intent, expires_at=WALL + timedelta(seconds=61))
        scenario.adapter = LaunchGrantAdapter(
            scenario.target,
            scenario.provider,
            replace(scenario.clock, valid_until=150),
            lambda: scenario.reading,
        )
    elif fault == "bad_version":
        intent = replace(intent, expected_version=True)
    elif fault == "long_id":
        intent = replace(intent, operation_id="x" * 257)
    else:
        scenario.adapter.bind(intent)
        intent = replace(intent, operation_id="another")
    count = len(scenario.adapter._bindings)
    with pytest.raises(GrantBindingError):
        scenario.adapter.bind(intent)
    assert len(scenario.adapter._bindings) == count
    assert not scenario.provider.changes


def test_fresh_inspection_can_resolve_a_lost_reply(scenario):
    scenario.provider.acknowledgement = "lost_after"
    assert apply(scenario) is None
    observed = apply(scenario)
    assert observed is not None
    assert change_confirmed(scenario.adapter.bind(scenario.intent).change, observed)
    assert len(scenario.provider.changes) == 1


def test_unknown_enforcement_stays_ambiguous_on_retry(scenario):
    scenario.provider.mode = "unknown"
    assert apply(scenario) is None
    scenario.advance(5)
    assert apply(scenario) is None
    assert len(scenario.provider.changes) == 1
    scenario.provider.mode = "normal"
    assert apply(scenario) is not None
    assert len(scenario.provider.changes) == 1


def test_ambiguous_retry_before_application_never_becomes_another_mutation(scenario):
    scenario.provider.acknowledgement = "lost_before"
    assert apply(scenario) is None
    scenario.provider.acknowledgement = "normal"
    assert apply(scenario) is None
    assert len(scenario.provider.changes) == 1
    destination = scenario.intent.destination.destination
    assert scenario.provider.grants.inspect(destination.host, destination.port).version == 0


@pytest.mark.parametrize("limit", [0, -1, float("nan"), float("inf")])
def test_provider_limit_requires_trusted_finite_positive_duration(scenario, limit):
    with pytest.raises(GrantBindingError, match="invalid_target"):
        LaunchGrantAdapter(
            replace(scenario.target, max_duration=limit),
            scenario.provider,
            scenario.clock,
            lambda: scenario.reading,
        )


def test_explicit_inspection_cannot_mutate_an_undelivered_command(scenario, monkeypatch):
    binding = scenario.adapter.bind(scenario.intent)
    monkeypatch.setattr(scenario.provider, "change", lambda *_: pytest.fail("inspection mutated"))
    observed = scenario.adapter.inspect_sandbox_network_change(scenario.intent, binding)
    assert observed.grant.version == 0 and observed.last_change is None
    assert scenario.adapter.apply_sandbox_network_change(scenario.intent, binding) is None


def test_withdrawal_corrections_have_bounded_separate_capacity(scenario):
    for index in range(MAX_WITHDRAWAL_IDS):
        scenario.adapter.bind(
            replace(scenario.intent, operation_id=f"withdraw-{index}", expires_at=None)
        )
    with pytest.raises(GrantBindingError, match="withdrawal_history_full"):
        scenario.adapter.bind(replace(scenario.intent, operation_id="overflow", expires_at=None))
    assert len(scenario.adapter._bindings) == MAX_WITHDRAWAL_IDS
    scenario.adapter.retire()
    assert not scenario.adapter._bindings and not scenario.adapter._delivered


def test_submicrosecond_shortening_is_not_attested_as_full_duration(scenario):
    clock = replace(scenario.clock, max_skew=2**-24, project_clock_bound_us=0)
    target = replace(scenario.target, max_duration=30 - 0.0000001)
    adapter = LaunchGrantAdapter(target, scenario.provider, clock, lambda: scenario.reading)
    binding = adapter.bind(scenario.intent)
    assert binding.change.expires_at < 130
    assert binding.bound_expires_at == scenario.intent.expires_at - timedelta(microseconds=1)


def test_missing_host_clock_guarantee_refuses_before_any_dispatch(clock_scenario, monkeypatch):
    state = clock_scenario
    original = state.adapter.bind(state.intent)
    adapter = LaunchGrantAdapter(
        state.target,
        state.provider,
        None,
        lambda: pytest.fail("missing UTC must not sample a clock"),
    )
    monkeypatch.setattr(
        state.provider, "capabilities", lambda *_: pytest.fail("missing UTC dispatched")
    )
    with pytest.raises(GrantBindingError, match=r"^host_clock_guarantee_unavailable$"):
        adapter.bind(state.intent)
    with pytest.raises(GrantBindingError, match=r"^host_clock_guarantee_unavailable$"):
        adapter.apply_sandbox_network_change(state.intent, original)
    with pytest.raises(GrantBindingError, match=r"^host_clock_guarantee_unavailable$"):
        _ = adapter.host_clock_bound_us
    assert len(state.provider.changes) == 0
    assert state.provider.grants.inspect(HTTP.host, HTTP.port).version == 0


@pytest.mark.parametrize("bound", [None, -1, True, 0.1, 2**63])
def test_project_clock_input_is_explicit_and_validated(clock_scenario, bound):
    state = clock_scenario
    clock = replace(state.clock, project_clock_bound_us=bound)
    reason = (
        "project_clock_guarantee_unavailable"
        if bound is None
        else "invalid_project_clock_guarantee"
    )
    with pytest.raises(GrantBindingError, match=reason):
        adapter = LaunchGrantAdapter(state.target, state.provider, clock, lambda: state.reading)
        adapter.bind(state.intent)
    assert not state.provider.changes


@pytest.mark.parametrize(
    "skew,project_bound,limit,anchor,duration,accepted",
    [
        (0, 0, 30, 100, 30, True),
        (0.25, 750_000, 29, 100, 30, True),
        (0.25, 750_000, 29 - 0.0000001, 100, 30, False),
        (0, 999_999, 28, 100, 30, False),
        (0, 1_000_000, 29, 100, 30, True),
        (1.25, 0, 60, 100, 30, False),
        (0, 0, 5, 100, 30, False),
        pytest.param(0.25, 0, 60, 100, 30, True, id="integral-control"),
        pytest.param(0.25, 0, 60, 100, 30.1, True, id="fractional-duration"),
        pytest.param(0.25, 0, 60, 100.01, 30, True, id="fractional-anchor"),
    ],
)
def test_local_clock_tolerance_precedes_dispatch(
    clock_scenario, skew, project_bound, limit, anchor, duration, accepted
):
    state = clock_scenario
    state.provider.now = anchor
    state.reading = ClockReading(WALL, anchor)
    state.intent = replace(state.intent, expires_at=WALL + timedelta(seconds=duration))
    clock = replace(
        state.clock,
        anchor=state.reading,
        max_skew=skew,
        project_clock_bound_us=project_bound,
    )
    adapter = LaunchGrantAdapter(
        replace(state.target, max_duration=limit), state.provider, clock, lambda: state.reading
    )
    if accepted:
        binding = adapter.bind(state.intent)
        duration_us = (state.intent.expires_at - WALL) // timedelta(microseconds=1)
        requested = (
            Fraction(anchor) + Fraction(duration_us - project_bound, 1_000_000) - Fraction(skew)
        )
        assert Fraction(binding.change.expires_at) <= min(
            requested, Fraction(anchor) + Fraction(limit)
        )
        assert binding.host_clock_bound_us == (Fraction(skew) * 1_000_000).__ceil__()
        assert binding.bound_expires_at <= state.intent.expires_at
        observed = adapter.apply_sandbox_network_change(state.intent, binding)
        assert state.provider.accepted == binding.change
        assert state.provider.grants.inspect(HTTP.host, HTTP.port).version == 1
        assert change_confirmed(binding.change, observed)
        exported = adapter.export_observation_interval(state.intent, binding, observed)
        epoch_us = (WALL - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
        center = epoch_us + (Fraction(binding.change.expires_at) - Fraction(anchor)) * 1_000_000
        assert exported.expires_at_us == (center - Fraction(skew) * 1_000_000).__floor__()
        assert exported.latest_expiry_us == (center + Fraction(skew) * 1_000_000).__ceil__()
        assert exported.latest_expiry_us + project_bound <= epoch_us + duration_us
    else:
        with pytest.raises(GrantBindingError, match="deadline_outside_tolerance"):
            adapter.bind(state.intent)
        assert not state.provider.changes


@pytest.mark.parametrize(
    "skew,elapsed,earliest_delta,latest_delta,expiry_delta,bound",
    [
        (0, 0, 0, 0, 30_000_000, 0),
        (0.125, 0.125, 0, 250_000, 29_750_000, 125_000),
        (2**-20, 2**-22, -1, 2, 29_999_998, 1),
    ],
)
def test_pure_utc_observation_export_rounds_outward(
    clock_scenario, monkeypatch, skew, elapsed, earliest_delta, latest_delta, expiry_delta, bound
):
    state = clock_scenario
    clock = replace(state.clock, max_skew=skew, project_clock_bound_us=0)
    adapter = LaunchGrantAdapter(state.target, state.provider, clock, lambda: state.reading)
    binding = adapter.bind(state.intent)
    assert Fraction(binding.change.expires_at) + Fraction(skew) <= 130
    state.advance(elapsed)
    observed = adapter.apply_sandbox_network_change(state.intent, binding)
    assert observed is not None
    assert change_confirmed(binding.change, observed)
    monkeypatch.setattr(adapter, "_clock", lambda: pytest.fail("export sampled clock"))
    monkeypatch.setattr(state.provider, "inspect", lambda *_: pytest.fail("export inspected"))
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("export mutated"))
    exported = adapter.export_observation_interval(state.intent, binding, observed)
    assert exported.earliest_us == 1_767_225_600_000_000 + earliest_delta
    assert exported.latest_us == 1_767_225_600_000_000 + latest_delta
    assert exported.expires_at_us == 1_767_225_600_000_000 + expiry_delta
    assert exported.latest_expiry_us == 1_767_225_630_000_000
    assert exported.host_clock_bound_us == adapter.host_clock_bound_us == bound
    assert type(exported.earliest_us) is int and type(exported.latest_us) is int
    proof = adapter.export_revoke_evidence(
        state.intent, binding, revision=1, pending_operation="withdraw"
    )
    assert proof.observation is observed and proof.approval == binding


def test_negative_epoch_observation_bounds_use_floor_not_truncation(clock_scenario):
    state = clock_scenario
    anchor = ClockReading(datetime(1969, 12, 31, 23, 59, 59, 999999, tzinfo=UTC), 100.0)
    clock = LaunchClock(anchor, 2**-20, 160, project_clock_bound_us=0)
    state.reading = anchor
    intent = replace(state.intent, expires_at=anchor.wall + timedelta(seconds=30))
    adapter = LaunchGrantAdapter(state.target, state.provider, clock, lambda: state.reading)
    binding = adapter.bind(intent)
    state.advance(2**-22)
    observed = adapter.apply_sandbox_network_change(intent, binding)
    exported = adapter.export_observation_interval(intent, binding, observed)
    assert (exported.earliest_us, exported.latest_us) == (-2, 1)


def test_export_requires_the_actual_last_observation_and_original_binding(clock_scenario):
    state = clock_scenario
    binding = state.adapter.bind(state.intent)
    observed = state.adapter.apply_sandbox_network_change(state.intent, binding)
    with pytest.raises(GrantBindingError, match="unverified_observation"):
        state.adapter.export_observation_interval(state.intent, binding, replace(observed))
    with pytest.raises(GrantBindingError, match="unverified_observation"):
        state.adapter.export_observation_interval(
            replace(state.intent, operation_id="other"), binding, observed
        )
    wrong_launch = replace(
        state.intent,
        destination=replace(
            state.intent.destination, host_launch=replace(LAUNCH, runner_id="other")
        ),
    )
    with pytest.raises(GrantBindingError, match="unverified_observation"):
        state.adapter.export_observation_interval(
            wrong_launch, replace(binding, intent=wrong_launch), observed
        )
    current = state.adapter.inspect_sandbox_network_change(state.intent, binding)
    with pytest.raises(GrantBindingError, match="unverified_observation"):
        state.adapter.export_observation_interval(state.intent, binding, observed)
    assert (
        state.adapter.export_observation_interval(
            state.intent, binding, current
        ).host_clock_bound_us
        == 250_000
    )


def test_potentially_applied_remote_clipping_stays_pending_until_withdrawal(
    clock_scenario, monkeypatch
):
    state = clock_scenario
    binding = state.adapter.bind(state.intent)
    original = state.provider.change

    def clipped(change):
        return original(replace(change, expires_at=105.0))

    monkeypatch.setattr(state.provider, "change", clipped)
    assert state.adapter.apply_sandbox_network_change(state.intent, binding) is None
    assert state.provider.grants.inspect(HTTP.host, HTTP.port).version == 1
    assert state.provider.grants.allows(HTTP.host, HTTP.port)
    observed = state.adapter.inspect_sandbox_network_change(state.intent, binding)
    with pytest.raises(GrantBindingError, match="unrelated_observation"):
        state.adapter.export_observation_interval(state.intent, binding, observed)
    monkeypatch.setattr(state.provider, "change", original)
    withdrawal = replace(
        state.intent, operation_id="withdraw", expected_version=1, expires_at=None
    )
    bound = state.adapter.bind(withdrawal)
    assert state.adapter.apply_sandbox_network_change(withdrawal, bound).remaining_access == "none"
    assert not state.provider.grants.allows(HTTP.host, HTTP.port)
    assert binding.change.expires_at == 129.75


@pytest.mark.parametrize("failure", ["clock", "provider", "malformed"])
def test_errors_after_possible_application_return_unknown_not_rejection(
    clock_scenario, monkeypatch, failure
):
    state = clock_scenario
    original = state.provider.change

    def deliver(change):
        observed = original(change)
        if failure == "clock":
            state.reading = replace(state.reading, wall=state.reading.wall + timedelta(seconds=1))
        elif failure == "provider":
            raise ValueError("reply decoding failed after mutation")
        else:
            return {"invalid": "reply"}
        return observed

    monkeypatch.setattr(state.provider, "change", deliver)
    assert apply(state) is None
    assert state.provider.grants.inspect(HTTP.host, HTTP.port).version == 1
    assert len(state.provider.changes) == 1
    assert state.provider.grants.allows(HTTP.host, HTTP.port)


def test_stale_closed_observation_never_confirms_a_withdrawal(clock_scenario, monkeypatch):
    state = clock_scenario
    assert apply(state) is not None
    withdrawal = replace(
        state.intent, operation_id="withdraw", expected_version=1, expires_at=None
    )
    binding = state.adapter.bind(withdrawal)
    state.provider.acknowledgement = "lost_after"
    assert state.adapter.apply_sandbox_network_change(withdrawal, binding) is None
    closed = state.provider.inspect(LAUNCH, HTTP)
    assert change_confirmed(binding.change, closed)
    state.advance(1)
    original = state.provider.inspect
    monkeypatch.setattr(state.provider, "inspect", lambda *_: closed)
    assert state.adapter.inspect_sandbox_network_change(withdrawal, binding) is None
    with pytest.raises(GrantBindingError, match="unverified_observation"):
        state.adapter.export_observation_interval(withdrawal, binding, closed)
    monkeypatch.setattr(state.provider, "inspect", original)
    current = state.adapter.inspect_sandbox_network_change(withdrawal, binding)
    assert change_confirmed(binding.change, current)
    assert (
        state.adapter.export_observation_interval(withdrawal, binding, current).expires_at_us
        is None
    )
    assert len(state.provider.changes) == 2


def test_ambiguous_withdrawal_clock_interval_does_not_confirm_closure(clock_scenario):
    state = clock_scenario
    assert apply(state) is not None
    state.provider.live_streams = True
    withdrawal = replace(
        state.intent, operation_id="withdraw", expected_version=1, expires_at=None
    )
    binding = state.adapter.bind(withdrawal)
    assert state.adapter.apply_sandbox_network_change(withdrawal, binding) is None
    observed = state.adapter.inspect_sandbox_network_change(withdrawal, binding)
    assert observed.remaining_access == "unknown" and not observed.affected_traffic_stopped
    assert not change_confirmed(binding.change, observed)
    exported = state.adapter.export_observation_interval(withdrawal, binding, observed)
    assert exported.expires_at_us is None
    assert exported.earliest_us <= exported.latest_us


def test_absent_utc_can_withdraw_existing_permission_but_cannot_acknowledge(clock_scenario):
    state = clock_scenario
    original_binding = state.adapter.bind(state.intent)
    assert state.adapter.apply_sandbox_network_change(state.intent, original_binding) is not None
    deadline = original_binding.change.expires_at
    adapter = LaunchGrantAdapter(
        state.target, state.provider, None, lambda: pytest.fail("no synthetic UTC")
    )
    withdrawal = replace(
        state.intent, operation_id="withdraw", expected_version=1, expires_at=None
    )
    binding = adapter.bind(withdrawal)
    assert adapter.apply_sandbox_network_change(withdrawal, binding) is None
    assert state.provider.grants.inspect(HTTP.host, HTTP.port).version == 2
    assert not state.provider.grants.allows(HTTP.host, HTTP.port)
    assert adapter.apply_sandbox_network_change(withdrawal, binding) is None
    assert adapter.inspect_sandbox_network_change(withdrawal, binding) is None
    assert len(state.provider.changes) == 2
    assert original_binding.change.expires_at == deadline
