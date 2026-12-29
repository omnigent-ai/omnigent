"""Provider-neutral confirmation without launch, transport or grant writers."""

from dataclasses import replace
from typing import Literal

import pytest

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
from omnigent.inner.egress.grants import GrantSnapshot, SandboxNetworkGrants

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


def grant_change(provider: NetworkControlProvider) -> NetworkGrantChange:
    observed = provider.inspect(LAUNCH, HTTP)
    assert observed is not None
    return NetworkGrantChange(
        LAUNCH, HTTP, observed.grant.generation, observed.grant.version, 110.0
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
