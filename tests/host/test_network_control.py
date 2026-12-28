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
from omnigent.inner.egress.grants import SandboxNetworkGrants

LAUNCH = NetworkControlLaunch("host", "session", "runner")
HTTP = HttpNetworkDestination("api.example.test", 443)
TCP = TcpEgressRoute("database", "data.example.test", 5432)


class FakeProvider:
    def __init__(
        self,
        *,
        launch: NetworkControlLaunch = LAUNCH,
        capabilities: NetworkControlCapabilities = NetworkControlCapabilities(True, True),
    ) -> None:
        self.launch = launch
        self.supported = capabilities
        self.now = 100.0
        self.grants = {
            destination: SandboxNetworkGrants(
                {(destination.host, destination.port)}, max_duration=30, clock=lambda: self.now
            )
            for destination in (HTTP, TCP)
        }
        self.accepted: dict[NetworkDestination, NetworkGrantChange] = {}
        self.enforced = True
        self.live_streams = False
        self.independent = False
        self.acknowledgement: Literal["normal", "lost_before", "lost_after"] = "normal"

    def capabilities(self, launch: NetworkControlLaunch) -> NetworkControlCapabilities:
        return self.supported if launch == self.launch else NetworkControlCapabilities()

    def inspect(
        self, launch: NetworkControlLaunch, destination: NetworkDestination
    ) -> NetworkGrantObservation:
        snapshot = self.grants[destination].inspect(destination.host, destination.port)
        remaining: Literal["none", "grant", "independent", "unknown"] = "unknown"
        deadline = None
        if self.enforced:
            if snapshot.allowed_at_inspection:
                remaining, deadline = "grant", snapshot.expires_at
            elif self.independent:
                remaining = "independent"
            elif not self.live_streams:
                remaining = "none"
        return NetworkGrantObservation(
            self.launch,
            destination,
            snapshot,
            self.now,
            self.accepted.get(destination),
            remaining,
            deadline,
            not self.live_streams,
        )

    def change(self, change: NetworkGrantChange) -> NetworkGrantObservation | None:
        capabilities = self.capabilities(change.launch)
        supported = (
            capabilities.http
            if isinstance(change.destination, HttpNetworkDestination)
            else capabilities.named_tcp
        )
        if not supported or self.acknowledgement == "lost_before":
            return None
        destination = change.destination
        store = self.grants[destination]
        conditions = {"generation": change.generation, "expected_version": change.expected_version}
        if change.expires_at is None:
            applied = store.revoke(destination.host, destination.port, **conditions)
        else:
            applied = store.grant(
                destination.host, destination.port, expires_at=change.expires_at, **conditions
            )
        if applied:
            self.accepted[destination] = change
        if self.acknowledgement == "lost_after":
            return None
        return self.inspect(change.launch, destination)


def grant_change(
    provider: NetworkControlProvider, destination: NetworkDestination = HTTP
) -> NetworkGrantChange:
    observed = provider.inspect(LAUNCH, destination)
    assert observed is not None
    return NetworkGrantChange(
        LAUNCH, destination, observed.grant.generation, observed.grant.version, 110.0
    )


@pytest.mark.parametrize(
    "supported,destination,confirmed",
    [
        (NetworkControlCapabilities(), HTTP, False),
        (NetworkControlCapabilities(), TCP, False),
        (NetworkControlCapabilities(http=True), HTTP, True),
        (NetworkControlCapabilities(http=True), TCP, False),
        (NetworkControlCapabilities(named_tcp=True), HTTP, False),
        (NetworkControlCapabilities(named_tcp=True), TCP, True),
    ],
)
def test_capabilities_default_off_and_remain_separate(
    supported: NetworkControlCapabilities, destination: NetworkDestination, confirmed: bool
) -> None:
    provider = FakeProvider(capabilities=supported)
    command = grant_change(provider, destination)
    assert change_confirmed(command, provider.change(command)) is confirmed
    observed = provider.inspect(LAUNCH, destination)
    assert observed.grant.version == int(confirmed)
    assert observed.grant.expires_at == (110 if confirmed else None)


@pytest.mark.parametrize("destination", [HTTP, TCP])
def test_approval_is_not_effective_access(destination: NetworkDestination) -> None:
    provider = FakeProvider()
    command = grant_change(provider, destination)
    initial = provider.inspect(LAUNCH, destination)
    assert initial.launch == LAUNCH
    assert initial.destination == destination
    assert initial.grant.generation is command.generation
    assert initial.grant.version == 0
    assert initial.grant.expires_at is None
    assert initial.remaining_access == "none"
    assert not change_confirmed(command, initial)
    provider.enforced = False
    observed = provider.change(command)
    assert observed is not None
    assert observed.grant.allowed_at_inspection
    assert observed.remaining_access == "unknown"
    assert not change_confirmed(command, observed)
    provider.enforced = True
    observed = provider.inspect(LAUNCH, destination)
    assert observed.effective_expires_at == command.expires_at
    assert observed.remaining_access == "grant"
    assert change_confirmed(command, observed)


@pytest.mark.parametrize("outcome", ["lost_before", "lost_after"])
@pytest.mark.parametrize("destination", [HTTP, TCP])
def test_ambiguous_retry_matches_operation_without_extending_expiry(
    outcome: Literal["lost_before", "lost_after"], destination: NetworkDestination
) -> None:
    provider = FakeProvider()
    command = grant_change(provider, destination)
    provider.acknowledgement = outcome
    assert not change_confirmed(command, provider.change(command))
    observed = provider.inspect(LAUNCH, destination)
    assert change_confirmed(command, observed) is (outcome == "lost_after")
    provider.now = 105
    provider.acknowledgement = "normal"
    assert change_confirmed(command, provider.change(command))
    assert change_confirmed(command, provider.change(command))
    extended = replace(command, expires_at=120)
    assert not change_confirmed(extended, provider.change(extended))
    assert provider.inspect(LAUNCH, destination).effective_expires_at == 110
    provider.now = 110
    assert not change_confirmed(command, provider.change(command))
    observed = provider.inspect(LAUNCH, destination)
    assert observed.grant.version == 2
    assert observed.grant.expires_at is None
    assert observed.remaining_access == "none"


@pytest.mark.parametrize("replacement", ["generation", "runner", "session", "host"])
def test_replacement_cannot_accept_or_confirm_old_change(replacement: str) -> None:
    original = FakeProvider()
    command = grant_change(original)
    assert change_confirmed(command, original.change(command))
    launch = LAUNCH
    if replacement != "generation":
        launch = replace(LAUNCH, **{f"{replacement}_id": "replacement"})
    current = FakeProvider(launch=launch)
    assert not change_confirmed(command, current.change(command))
    observed = current.inspect(LAUNCH, HTTP)
    assert observed.launch == launch
    assert observed.grant.generation is not command.generation
    assert observed.grant.version == 0
    assert observed.remaining_access == "none"


@pytest.mark.parametrize("destination", [HTTP, TCP])
@pytest.mark.parametrize("independent", [False, True])
def test_revoke_requires_stream_closure_or_effective_independent_access(
    destination: NetworkDestination, independent: bool
) -> None:
    provider = FakeProvider()
    grant = grant_change(provider, destination)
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
    observed = provider.inspect(LAUNCH, destination)
    assert observed.remaining_access == ("independent" if independent else "none")
    assert observed.effective_expires_at is None
    assert change_confirmed(revoke, observed)
    assert not change_confirmed(grant, provider.change(grant))
    assert provider.inspect(LAUNCH, destination).grant.version == 2


@pytest.mark.parametrize(
    "mismatch",
    [
        "launch",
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
def test_confirmation_requires_exact_command_and_observed_state(mismatch: str) -> None:
    provider = FakeProvider()
    command = grant_change(provider)
    observed = provider.change(command)
    assert observed is not None
    assert change_confirmed(command, observed)
    if mismatch == "launch":
        observed = replace(observed, launch=replace(LAUNCH, runner_id="replacement"))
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
