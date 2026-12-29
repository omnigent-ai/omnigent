"""Provider-neutral confirmation without launch, transport or grant writers."""

import asyncio
import time
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Literal

import pytest

from omnigent.host.local_network_control import LocalNetworkControlProvider
from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlCapabilities,
    NetworkControlLaunch,
    NetworkControlProvider,
    NetworkDestination,
    NetworkGrantChange,
    NetworkGrantObservation,
    change_confirmed,
)
from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.ca import ensure_ca
from omnigent.inner.egress.grants import GrantSnapshot, SandboxNetworkGrants
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules

LAUNCH = NetworkControlLaunch("host", "session", "runner")
HTTP = HttpNetworkDestination("api.example.test", 443)
TCP = TcpEgressRoute("database", "data.example.test", 5432)


class FakeProvider:
    def __init__(self) -> None:
        self.now = 100.0
        self.grants = SandboxNetworkGrants(
            {(HTTP.host, HTTP.port)}, max_duration=30, clock=lambda: self.now
        )
        self.accepted: NetworkGrantChange | None = None
        self.live_streams = False
        self.independent = False
        self.acknowledgement: Literal["normal", "lost_before", "lost_after"] = "normal"

    def capabilities(self, launch: NetworkControlLaunch) -> NetworkControlCapabilities:
        return NetworkControlCapabilities(http=True)

    def inspect(
        self, launch: NetworkControlLaunch, destination: NetworkDestination
    ) -> NetworkGrantObservation:
        snapshot = self.grants.inspect(destination.host, destination.port)
        remaining: Literal["none", "grant", "independent", "unknown"] = "unknown"
        deadline = None
        if snapshot.allowed_at_inspection:
            remaining, deadline = "grant", snapshot.expires_at
        elif self.independent:
            remaining = "independent"
        elif not self.live_streams:
            remaining = "none"
        return NetworkGrantObservation(
            LAUNCH,
            destination,
            snapshot,
            self.now,
            self.accepted,
            remaining,
            deadline,
            not self.live_streams,
        )

    def change(self, change: NetworkGrantChange) -> NetworkGrantObservation | None:
        if self.acknowledgement == "lost_before":
            return None
        destination = change.destination
        conditions = {"generation": change.generation, "expected_version": change.expected_version}
        if change.expires_at is None:
            applied = self.grants.revoke(destination.host, destination.port, **conditions)
        else:
            applied = self.grants.grant(
                destination.host, destination.port, expires_at=change.expires_at, **conditions
            )
        if applied:
            self.accepted = change
        if self.acknowledgement == "lost_after":
            return None
        return self.inspect(change.launch, destination)


def grant_change(
    provider: NetworkControlProvider, *, expires_at: float = 110.0
) -> NetworkGrantChange:
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed is not None
    return NetworkGrantChange(
        LAUNCH, HTTP, observed.grant.generation, observed.grant.version, expires_at
    )


@pytest.fixture
def confirmed_grant() -> tuple[NetworkGrantChange, NetworkGrantObservation]:
    command = NetworkGrantChange(LAUNCH, HTTP, object(), 0, 110.0)
    observed = NetworkGrantObservation(
        LAUNCH,
        HTTP,
        GrantSnapshot(command.generation, 1, 110.0, False),
        100.0,
        command,
        "grant",
        110.0,
        False,
    )
    return command, observed


@pytest.mark.parametrize(
    "remaining_access,deadline,traffic_stopped,confirmed",
    [
        pytest.param("independent", 101.0, False, False, id="independent-future"),
        pytest.param("independent", 100.0, False, False, id="independent-now"),
        pytest.param("independent", 99.0, False, False, id="independent-past"),
        pytest.param("none", 101.0, True, False, id="none-finite-deadline"),
        pytest.param("none", None, False, False, id="none-active-traffic"),
        pytest.param("unknown", None, True, False, id="unknown-stopped-traffic"),
        pytest.param("independent", None, False, True, id="independent-nonexpiring"),
        pytest.param("none", None, True, True, id="none-stopped-traffic"),
    ],
)
def test_revoke_confirmation_requires_nonexpiring_effective_access(
    confirmed_grant: tuple[NetworkGrantChange, NetworkGrantObservation],
    remaining_access: Literal["none", "independent", "unknown"],
    deadline: float | None,
    traffic_stopped: bool,
    confirmed: bool,
) -> None:
    command, observed = confirmed_grant
    revoke = replace(command, expires_at=None)
    observed = replace(
        observed,
        grant=replace(observed.grant, expires_at=None),
        last_change=revoke,
        remaining_access=remaining_access,
        effective_expires_at=deadline,
        affected_traffic_stopped=traffic_stopped,
    )
    assert change_confirmed(revoke, observed) is confirmed


def test_capabilities_default_off() -> None:
    capabilities = NetworkControlCapabilities()
    assert capabilities.http is False
    assert capabilities.named_tcp is False


@pytest.mark.parametrize("outcome", ["lost_before", "lost_after"])
def test_ambiguous_retry_matches_operation_without_extending_expiry(
    outcome: Literal["lost_before", "lost_after"],
) -> None:
    provider = FakeProvider()
    command = grant_change(provider)
    provider.acknowledgement = outcome
    assert not change_confirmed(command, provider.change(command))
    observed = provider.inspect(LAUNCH, HTTP)
    assert change_confirmed(command, observed) is (outcome == "lost_after")
    provider.now = 105
    provider.acknowledgement = "normal"
    assert change_confirmed(command, provider.change(command))
    assert change_confirmed(command, provider.change(command))
    extended = replace(command, expires_at=120)
    assert not change_confirmed(extended, provider.change(extended))
    assert provider.inspect(LAUNCH, HTTP).effective_expires_at == 110
    provider.now = 110
    assert not change_confirmed(command, provider.change(command))
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.grant.version == 2
    assert observed.grant.expires_at is None
    assert observed.remaining_access == "none"


@pytest.mark.parametrize("independent", [False, True])
def test_revoke_requires_stream_closure_or_effective_independent_access(
    independent: bool,
) -> None:
    provider = FakeProvider()
    grant = grant_change(provider)
    provider.change(grant)
    revoke = replace(grant, expected_version=1, expires_at=None)
    provider.live_streams = True
    provider.acknowledgement = "lost_after"
    assert not change_confirmed(revoke, provider.change(revoke))
    provider.now = 105
    provider.acknowledgement = "normal"
    observed = provider.change(revoke)
    assert observed is not None
    assert not observed.grant.allowed_at_inspection
    assert not observed.affected_traffic_stopped
    assert observed.remaining_access == "unknown"
    assert not change_confirmed(revoke, observed)
    if independent:
        provider.independent = True
    else:
        provider.live_streams = False
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.remaining_access == ("independent" if independent else "none")
    assert observed.effective_expires_at is None
    assert change_confirmed(revoke, observed)
    assert not change_confirmed(grant, provider.change(grant))
    assert provider.inspect(LAUNCH, HTTP).grant.version == 2


@pytest.mark.parametrize(
    "mismatch",
    [
        "host",
        "session",
        "runner",
        "destination",
        "generation",
        "version",
        "deadline",
        "closed",
        "last_launch",
        "last_destination",
        "last_generation",
        "last_version",
        "last_deadline",
        "no_command",
        "access",
        "effective_deadline",
        "expired",
    ],
)
def test_confirmation_requires_exact_command_and_observed_state(
    mismatch: str, confirmed_grant: tuple[NetworkGrantChange, NetworkGrantObservation]
) -> None:
    command, observed = confirmed_grant
    assert change_confirmed(command, observed)
    if mismatch in ("host", "session", "runner"):
        observed = replace(observed, launch=replace(LAUNCH, **{f"{mismatch}_id": "replacement"}))
    elif mismatch == "destination":
        observed = replace(observed, destination=HttpNetworkDestination(HTTP.host, 8443))
    elif mismatch in ("generation", "version", "closed"):
        value = {"generation": object(), "version": 2, "closed": True}[mismatch]
        observed = replace(observed, grant=replace(observed.grant, **{mismatch: value}))
    elif mismatch == "deadline":
        observed = replace(observed, grant=replace(observed.grant, expires_at=120))
    elif mismatch.startswith("last_"):
        changes = {
            "last_launch": {"launch": replace(LAUNCH, session_id="other")},
            "last_destination": {"destination": TCP},
            "last_generation": {"generation": object()},
            "last_version": {"expected_version": 1},
            "last_deadline": {"expires_at": 120},
        }
        observed = replace(observed, last_change=replace(command, **changes[mismatch]))
    elif mismatch == "no_command":
        observed = replace(observed, last_change=None)
    elif mismatch == "access":
        observed = replace(observed, remaining_access="unknown")
    elif mismatch == "effective_deadline":
        observed = replace(observed, effective_expires_at=120)
    else:
        observed = replace(observed, observed_at=110)
    assert not change_confirmed(command, observed)


def test_newer_operation_supersedes_matching_access_and_revoke_evidence() -> None:
    provider = FakeProvider()
    first = grant_change(provider)
    provider.change(first)
    same_access = replace(first, expected_version=1)
    observed = provider.change(same_access)
    assert change_confirmed(same_access, observed)
    assert not change_confirmed(first, observed)
    revoke = replace(first, expected_version=2, expires_at=None)
    assert change_confirmed(revoke, provider.change(revoke))
    newer_revoke = replace(revoke, expected_version=3)
    observed = provider.change(newer_revoke)
    assert change_confirmed(newer_revoke, observed)
    assert not change_confirmed(revoke, observed)
    delayed_grant = replace(first, expected_version=2)
    assert not change_confirmed(delayed_grant, provider.change(delayed_grant))


@pytest.fixture
async def local_http_enforcement(tmp_path):
    ca_paths = ensure_ca(cache_dir=tmp_path)
    async with AsyncExitStack() as stack:

        async def create(*, owned=True, start=True, clock=time.monotonic):
            grants = (
                SandboxNetworkGrants({(HTTP.host, HTTP.port)}, max_duration=60, clock=clock)
                if owned
                else None
            )
            proxy = EgressProxy(
                [],
                *ca_paths,
                network_grants=grants,
                optional_rules=parse_rules([f"GET {HTTP.host}:{HTTP.port}/optional/**"])
                if owned
                else None,
            )
            stack.push_async_callback(proxy.stop)
            if start:
                await proxy.start_tcp()
            return proxy, grants

        yield create


def test_local_provider_is_inert_without_a_binding() -> None:
    provider = LocalNetworkControlProvider(
        clock=lambda: pytest.fail("disabled path sampled clock")
    )
    assert provider.capabilities(LAUNCH) == NetworkControlCapabilities()
    assert provider.inspect(LAUNCH, HTTP) is None
    assert provider.inspect(LAUNCH, TCP) is None
    command = NetworkGrantChange(LAUNCH, HTTP, object(), 0, 110)
    assert provider.change(command) is None
    provider.close()


async def test_local_binding_requires_exclusive_live_owned_enforcement(local_http_enforcement):
    provider = LocalNetworkControlProvider()
    with pytest.raises(ValueError, match="mutually exclusive"):
        provider.bind(LAUNCH)
    proxy, _ = await local_http_enforcement()
    with pytest.raises(ValueError, match="mutually exclusive"):
        provider.bind(LAUNCH, http=proxy, named_tcp=proxy)
    for options, error in [({"owned": False}, "no owned"), ({"start": False}, "not serving")]:
        unsupported, _ = await local_http_enforcement(**options)
        with pytest.raises(ValueError, match=error):
            provider.bind(LAUNCH, http=unsupported)
    assert provider.capabilities(LAUNCH) == NetworkControlCapabilities()
    provider.bind(LAUNCH, http=proxy)
    with pytest.raises(ValueError, match="fresh grant generation"):
        provider.bind(replace(LAUNCH, runner_id="replacement"), http=proxy)
    with pytest.raises(ValueError, match="already controlled"):
        LocalNetworkControlProvider().bind(replace(LAUNCH, host_id="other"), http=proxy)
    assert provider.capabilities(LAUNCH) == NetworkControlCapabilities(http=True)


@pytest.mark.parametrize("replacement", ["generation", "host_id", "session_id", "runner_id"])
async def test_local_replacement_closes_old_generation(local_http_enforcement, replacement):
    provider = LocalNetworkControlProvider()
    original, old_grants = await local_http_enforcement()
    provider.bind(LAUNCH, http=original)
    command = grant_change(provider, expires_at=time.monotonic() + 20)
    assert change_confirmed(command, provider.change(command))
    launch = (
        LAUNCH if replacement == "generation" else replace(LAUNCH, **{replacement: "replacement"})
    )
    current, new_grants = await local_http_enforcement()
    provider.bind(launch, http=current)
    assert old_grants.inspect(HTTP.host, HTTP.port).closed
    assert not old_grants.allows(HTTP.host, HTTP.port)
    assert not change_confirmed(command, provider.change(command))
    observed = provider.inspect(launch, HTTP)
    assert observed.grant.generation is not command.generation
    assert observed.grant.version == 0
    assert observed.remaining_access == "none"
    assert not change_confirmed(command, observed)
    assert provider.inspect(launch, TcpEgressRoute("service", HTTP.host, HTTP.port)) is None
    assert new_grants.inspect(HTTP.host, HTTP.port).version == 0
    provider.close()
    assert new_grants.inspect(HTTP.host, HTTP.port).closed
    assert provider.inspect(launch, HTTP) is None


@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("fault", ["exception", "lost"])
async def test_local_ambiguous_response_needs_fresh_inspection(
    local_http_enforcement, monkeypatch, stage, fault
):
    proxy, grants = await local_http_enforcement()
    provider = LocalNetworkControlProvider()
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider, expires_at=time.monotonic() + 20)
    original = proxy.network_grant_status
    calls = 0

    def status(*args):
        nonlocal calls
        calls += 1
        if calls == (1 if stage == "before" else 2):
            if fault == "exception":
                raise TimeoutError("enforcement observation unavailable")
            return None
        return original(*args)

    monkeypatch.setattr(proxy, "network_grant_status", status)
    assert provider.change(command) is None
    assert grants.inspect(HTTP.host, HTTP.port).version == int(stage == "after")
    monkeypatch.setattr(proxy, "network_grant_status", original)
    assert change_confirmed(command, provider.inspect(LAUNCH, HTTP)) is (stage == "after")
    inspected = []
    inspect_once = provider._inspect

    def counted(*args):
        inspected.append(args)
        return inspect_once(*args)

    monkeypatch.setattr(provider, "_inspect", counted)
    assert change_confirmed(command, provider.change(command))
    assert len(inspected) == 1
    inspected.clear()
    assert change_confirmed(command, provider.change(command))
    assert len(inspected) == 1
    assert not change_confirmed(
        replace(command, expires_at=command.expires_at + 1), provider.change(command)
    )
    assert grants.inspect(HTTP.host, HTTP.port).expires_at == command.expires_at
    revoke = replace(command, expected_version=1, expires_at=None)
    assert change_confirmed(revoke, provider.change(revoke))
    assert not change_confirmed(command, provider.change(command))


@pytest.mark.parametrize("after_mutation", [False, True])
async def test_local_writer_exception_never_becomes_a_receipt(
    local_http_enforcement, monkeypatch, after_mutation
):
    proxy, grants = await local_http_enforcement()
    provider = LocalNetworkControlProvider()
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider, expires_at=time.monotonic() + 20)
    original = grants.grant

    def fail(*args, **kwargs):
        if after_mutation:
            original(*args, **kwargs)
        raise RuntimeError("writer outcome unavailable")

    monkeypatch.setattr(grants, "grant", fail)
    assert provider.change(command) is None
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.last_change is None
    assert observed.grant.version == int(after_mutation)
    assert not change_confirmed(command, observed)
    monkeypatch.setattr(grants, "grant", original)
    if after_mutation:
        assert not change_confirmed(command, provider.change(command))
        command = replace(command, expected_version=1)
    assert change_confirmed(command, provider.change(command))


@pytest.mark.parametrize("operation", ["grant", "revoke"])
@pytest.mark.parametrize("delivered", [False, True])
async def test_local_exact_retry_recovers_only_failed_notification(
    local_http_enforcement, monkeypatch, operation, delivered
):
    proxy, grants = await local_http_enforcement()
    provider = LocalNetworkControlProvider()
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider, expires_at=time.monotonic() + 20)
    if operation == "revoke":
        assert change_confirmed(command, provider.change(command))
        command = replace(command, expected_version=1, expires_at=None)
    notify = grants._on_change
    notifications = []

    def fail():
        notifications.append(True)
        if delivered:
            notify()
        raise RuntimeError("notification response lost")

    with monkeypatch.context() as patch:
        patch.setattr(grants, "_on_change", fail)
        assert provider.change(command) is None
        applied = grants.inspect(HTTP.host, HTTP.port)
        assert applied.version == command.expected_version + 1
        assert applied.expires_at == command.expires_at
        assert not change_confirmed(command, provider.inspect(LAUNCH, HTTP))
        patch.setattr(
            grants, operation, lambda *args, **kwargs: pytest.fail("retry mutated grant")
        )
        assert provider.change(command) is None
        assert len(notifications) == 2
        patch.setattr(grants, "_on_change", None)
        assert provider.change(command) is None
        assert grants.inspect(HTTP.host, HTTP.port) == applied
        patch.setattr(grants, "_on_change", notify)
        inspected = []
        original_inspect = provider._inspect

        def counted(*args):
            inspected.append(args)
            return original_inspect(*args)

        patch.setattr(provider, "_inspect", counted)
        assert change_confirmed(command, provider.change(command))
        assert len(inspected) == 1
        assert grants.inspect(HTTP.host, HTTP.port) == applied


async def test_local_unrelated_mutation_notification_is_not_an_exact_receipt(
    local_http_enforcement, monkeypatch
):
    proxy, grants = await local_http_enforcement()
    provider = LocalNetworkControlProvider()
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider, expires_at=time.monotonic() + 20)
    original_grant = grants.grant

    def fail():
        raise RuntimeError("notification unavailable")

    def unrelated(*args, **kwargs):
        return original_grant(*args, **kwargs, approval_id="review")

    with monkeypatch.context() as patch:
        patch.setattr(grants, "_on_change", fail)
        patch.setattr(grants, "grant", unrelated)
        assert provider.change(command) is None
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.grant.version == 1
    assert observed.grant.expires_at == command.expires_at
    assert observed.last_change is None
    assert not change_confirmed(command, observed)
    assert not change_confirmed(command, provider.change(command))
    assert grants.inspect(HTTP.host, HTTP.port).version == 1


@pytest.mark.parametrize("intervening", ["expiry", "independent"])
async def test_local_notification_retry_preserves_stale_operation(
    local_http_enforcement, monkeypatch, intervening
):
    now = [100.0]
    proxy, grants = await local_http_enforcement(clock=lambda: now[0])
    provider = LocalNetworkControlProvider(clock=lambda: now[0])
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider)

    def fail():
        raise RuntimeError("notification response lost")

    with monkeypatch.context() as patch:
        patch.setattr(grants, "_on_change", fail)
        assert provider.change(command) is None
    if intervening == "expiry":
        now[0] = command.expires_at
    else:
        assert grants.grant(
            HTTP.host,
            HTTP.port,
            generation=command.generation,
            expected_version=1,
            expires_at=120,
            approval_id="review",
        )
    before = grants.inspect(HTTP.host, HTTP.port)
    monkeypatch.setattr(
        grants, "grant", lambda *args, **kwargs: pytest.fail("retry mutated grant")
    )
    observed = provider.change(command)
    assert observed.last_change == command
    assert observed.grant == before
    assert observed.grant.version == 2
    assert observed.grant.expires_at == (None if intervening == "expiry" else 120)
    assert not change_confirmed(command, observed)


@pytest.mark.parametrize("other_deadline", [108.0, 120.0])
async def test_local_overlapping_approval_keeps_its_own_deadline(
    local_http_enforcement, other_deadline
):
    now = [100.0]
    proxy, grants = await local_http_enforcement(clock=lambda: now[0])
    provider = LocalNetworkControlProvider(clock=lambda: now[0])
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider)
    assert change_confirmed(command, provider.change(command))
    assert grants.grant(
        HTTP.host,
        HTTP.port,
        generation=command.generation,
        expected_version=1,
        expires_at=other_deadline,
        approval_id="review",
    )
    revoke = replace(command, expected_version=2, expires_at=None)
    observed = provider.change(revoke)
    assert observed.remaining_access == "grant"
    assert observed.effective_expires_at == observed.grant.expires_at == other_deadline
    assert not change_confirmed(revoke, observed)
    now[0] = other_deadline
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.grant.version == 4
    assert observed.remaining_access == "none"
    assert not change_confirmed(revoke, observed)
    fresh = replace(revoke, expected_version=4)
    assert change_confirmed(fresh, provider.change(fresh))


async def test_local_shutdown_and_wrong_loop_cannot_confirm_grant(local_http_enforcement):
    proxy, grants = await local_http_enforcement()
    provider = LocalNetworkControlProvider()
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider, expires_at=time.monotonic() + 20)
    assert change_confirmed(command, provider.change(command))
    wrong_session = replace(
        command,
        launch=replace(LAUNCH, session_id="replacement"),
        expected_version=1,
        expires_at=None,
    )
    assert provider.change(wrong_session) is None
    assert grants.inspect(HTTP.host, HTTP.port).version == 1
    assert await asyncio.to_thread(provider.inspect, LAUNCH, HTTP) is None
    assert await asyncio.to_thread(provider.capabilities, LAUNCH) == NetworkControlCapabilities()
    assert await asyncio.to_thread(provider.change, replace(command, expected_version=1)) is None
    await asyncio.wait_for(proxy.stop(), 3)
    assert grants.inspect(HTTP.host, HTTP.port).closed
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.remaining_access == "none"
    assert observed.affected_traffic_stopped
    assert not change_confirmed(command, observed)
    assert provider.capabilities(LAUNCH) == NetworkControlCapabilities()
    assert provider.change(replace(command, expected_version=1)) is None


@pytest.mark.parametrize("operation", ["close", "replace"])
def test_closed_loop_notification_failure_detaches_binding(tmp_path, operation):
    provider = LocalNetworkControlProvider()
    ca_paths = ensure_ca(cache_dir=tmp_path)

    async def create_proxy():
        grants = SandboxNetworkGrants({(HTTP.host, HTTP.port)}, max_duration=60)
        proxy = EgressProxy(
            parse_rules([f"GET {HTTP.host}:{HTTP.port}/baseline/**"]),
            *ca_paths,
            network_grants=grants,
            optional_rules=parse_rules([f"GET {HTTP.host}:{HTTP.port}/optional/**"]),
        )
        await proxy.start_tcp()
        return proxy, grants

    async def lose_loop():
        proxy, grants = await create_proxy()
        provider.bind(LAUNCH, http=proxy)
        command = grant_change(provider, expires_at=time.monotonic() + 20)
        assert change_confirmed(command, provider.change(command))
        # Drain real listeners before deliberately losing the lifecycle's loop.
        for listener in proxy._servers:
            listener.close()
            await listener.wait_closed()
        proxy._servers.clear()
        return grants, command

    with asyncio.Runner() as owner:
        old_grants, command = owner.run(lose_loop())

    def assert_detached():
        assert old_grants.inspect(HTTP.host, HTTP.port).closed
        assert provider._binding is None
        assert provider.capabilities(LAUNCH) == NetworkControlCapabilities()
        assert provider.inspect(LAUNCH, HTTP) is None
        assert provider.change(command) is None
        provider.close()

    if operation == "close":
        with pytest.raises(RuntimeError, match="Event loop is closed"):
            provider.close()
        assert_detached()
        return

    async def replace_after_loss():
        candidate, candidate_grants = await create_proxy()
        try:
            snapshot = candidate_grants.inspect(HTTP.host, HTTP.port)
            assert candidate_grants.grant(
                HTTP.host,
                HTTP.port,
                generation=snapshot.generation,
                expected_version=0,
                expires_at=time.monotonic() + 20,
                approval_id="review",
            )
            with pytest.raises(RuntimeError, match="Event loop is closed"):
                provider.bind(LAUNCH, http=candidate)
            assert_detached()
            closed = candidate_grants.inspect(HTTP.host, HTTP.port)
            assert closed.closed
            assert candidate.network_grant_status(HTTP.host, HTTP.port, closed).baseline
            with pytest.raises(ValueError, match="live grant generation"):
                provider.bind(LAUNCH, http=candidate)
            fresh, fresh_grants = await create_proxy()
            try:
                provider.bind(LAUNCH, http=fresh)
                observed = provider.inspect(LAUNCH, HTTP)
                assert observed.last_change is None
                assert not fresh_grants.allows(HTTP.host, HTTP.port)
                assert not change_confirmed(command, provider.change(command))
            finally:
                await asyncio.wait_for(fresh.stop(), 3)
        finally:
            await asyncio.wait_for(candidate.stop(), 3)

    with asyncio.Runner() as replacement_owner:
        replacement_owner.run(replace_after_loss())


async def test_local_observation_detects_expiry_during_evidence_collection(
    local_http_enforcement, monkeypatch
):
    now = [100.0]
    proxy, grants = await local_http_enforcement(clock=lambda: now[0])
    provider = LocalNetworkControlProvider(clock=lambda: now[0])
    provider.bind(LAUNCH, http=proxy)
    command = grant_change(provider)
    assert change_confirmed(command, provider.change(command))
    now[0] = 105
    monkeypatch.setattr(
        grants, "grant", lambda *args, **kwargs: pytest.fail("retry renewed grant")
    )
    assert change_confirmed(command, provider.change(command))
    original = proxy.network_grant_status

    def cross_deadline(*args):
        result = original(*args)
        now[0] = 110
        return result

    monkeypatch.setattr(proxy, "network_grant_status", cross_deadline)
    assert provider.inspect(LAUNCH, HTTP) is None
    monkeypatch.setattr(proxy, "network_grant_status", original)
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed.observed_at == 110
    assert observed.grant.version == 2
    assert observed.grant.expires_at is None
    assert not change_confirmed(command, observed)
