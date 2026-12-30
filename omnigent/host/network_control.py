"""Internal, inert contract for trusted host network control.

Only authenticated session-plane callers may supply the existing host/session/
runner launch identifiers and the grant store's opaque generation. Project
approval belongs upstream; this boundary reports enforcement, not approval.
Nothing imports this module on a production path or advertises it on the wire.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.grants import GrantSnapshot


@dataclass(frozen=True)
class NetworkControlCapabilities:
    """Absent/older implementations support neither kind of control."""

    http: bool = False
    named_tcp: bool = False


@dataclass(frozen=True)
class NetworkControlLaunch:
    """Existing trusted launch identifiers, never sandbox-supplied credentials."""

    host_id: str
    session_id: str
    runner_id: str


@dataclass(frozen=True)
class HttpNetworkDestination:
    """Exact trusted HTTP destination; existing L7 policy still applies."""

    host: str
    port: int


NetworkDestination = HttpNetworkDestination | TcpEgressRoute


@dataclass(frozen=True)
class NetworkGrantChange:
    """Conditional command; None revokes, otherwise an absolute host deadline.

    Retry this entire value unchanged after an ambiguous outcome. The generation
    comes from SandboxNetworkGrants, not a new token or a remote monotonic clock.
    Destinations and policy are already validated by the trusted launch owner.
    """

    launch: NetworkControlLaunch
    destination: NetworkDestination
    generation: object
    expected_version: int
    expires_at: float | None


@dataclass(frozen=True)
class NetworkGrantObservation:
    """One current provider observation, including remaining effective access.

    ``grant`` is the approval gate's snapshot, not proof of effective access.
    All times are local to the observing host. ``effective_expires_at`` bounds
    enforced grant access; None also represents unbounded independent access.
    ``independent`` means all remaining access is confirmed under another
    nonexpiring bound policy, without this grant. ``unknown`` never confirms a change.
    """

    launch: NetworkControlLaunch
    destination: NetworkDestination
    grant: GrantSnapshot
    observed_at: float
    last_change: NetworkGrantChange | None
    remaining_access: Literal["none", "grant", "independent", "unknown"]
    effective_expires_at: float | None
    affected_traffic_stopped: bool


class NetworkControlProvider(Protocol):
    """Portable local interface; implementations own atomicity and enforcement.

    Providers bind controls to the exact launch and grant generation. Changes
    compare generation/version atomically, retaining the last accepted command
    for inspection. Rejection never changes its deadline. Missing capabilities
    deny changes; HTTP and named TCP support are independent.

    A provider must enforce expiry for live traffic, and report unknown while
    enforcement or closure is uncertain. Denying new requests alone does not
    stop existing streams. Calls return current observations; None or exceptions
    leave the outcome ambiguous. Inspect before claiming success after a retry.
    """

    def capabilities(self, launch: NetworkControlLaunch) -> NetworkControlCapabilities:
        """Report controls supported for this exact trusted launch."""
        ...

    def change(self, change: NetworkGrantChange) -> NetworkGrantObservation | None:
        """Conditionally apply a command, without refreshing retry deadlines."""
        ...

    def inspect(
        self, launch: NetworkControlLaunch, destination: NetworkDestination
    ) -> NetworkGrantObservation | None:
        """Read current state, including the last accepted exact operation."""
        ...


def change_confirmed(change: NetworkGrantChange, observed: NetworkGrantObservation | None) -> bool:
    """Confirm only the exact command and effective state at inspection time.

    This consumes a fresh trusted observation, never a cached acknowledgement.
    It neither authenticates callers nor applies, retries or renews any grant.
    """
    if observed is None or observed.last_change is None:
        return False
    accepted = observed.last_change
    if (
        observed.launch != change.launch
        or observed.destination != change.destination
        or observed.grant.generation is not change.generation
        or accepted.launch != change.launch
        or accepted.destination != change.destination
        or accepted.generation is not change.generation
        or accepted.expected_version != change.expected_version
        or accepted.expires_at != change.expires_at
        or observed.grant.version != change.expected_version + 1
        or observed.grant.expires_at != change.expires_at
    ):
        return False
    if change.expires_at is not None:
        return (
            not observed.grant.closed
            and observed.remaining_access == "grant"
            and observed.effective_expires_at == change.expires_at
            and observed.observed_at < change.expires_at
        )
    return observed.effective_expires_at is None and (
        observed.remaining_access == "independent"
        or (observed.remaining_access == "none" and observed.affected_traffic_stopped)
    )
