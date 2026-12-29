"""Opt-in, in-process enforcement provider; production launchers do not import it.

The trusted launch owner supplies one actual enforcement instance and retains all
writers in the host. No RPC, sandbox handle, approval decision or grant store is
introduced here. HTTP calls must run on the proxy's serving loop. TCP mutations
and teardown may wait for the broker condition; callers must run those off the
host event loop.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from threading import Lock
from typing import Literal

from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlCapabilities,
    NetworkControlLaunch,
    NetworkDestination,
    NetworkGrantChange,
    NetworkGrantObservation,
)
from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.grants import (
    GrantEnforcementStatus,
    GrantSnapshot,
    SandboxNetworkGrants,
    _destination,
    _GrantNotificationError,
)
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.tcp_egress import TcpEgressBroker

logger = logging.getLogger(__name__)


@dataclass
class _Binding:
    launch: NetworkControlLaunch
    grants: SandboxNetworkGrants
    http: EgressProxy | None
    named_tcp: TcpEgressBroker | None
    accepted: dict[NetworkDestination, NetworkGrantChange] = field(default_factory=dict)
    unnotified: set[NetworkDestination] = field(default_factory=set)


class LocalNetworkControlProvider:
    """Bind one trusted launch and generation; absence supports no control.

    Replacement closes the old generation before publishing the new binding.
    Closing state withdraws optional access through the enforcement owner's
    notification; it does not claim that traffic has finished draining. The
    launch owner still owns listener shutdown and must bound its cleanup.

    This lock serializes commands and their receipts, never admission callbacks.
    Grant writers release their lock before notifying enforcement. The broker's
    predicate only tries the grant lock, so broker -> grant cannot wait on the
    opposite lock order. No call retries, polls or waits for traffic retirement.
    After interrupted access, a new grant stays unconfirmed while traffic is
    recorded. HTTP counts affected handlers and their transport closure receipts.

    The frozen command API owns one "default" approval per destination, not
    multiple independent provider leases. Trusted independent writers must use
    distinct IDs. Snapshots aggregate their expiry; per-approval control and
    evidence require a versioned API.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = Lock()
        self._binding: _Binding | None = None

    def bind(
        self,
        launch: NetworkControlLaunch,
        *,
        http: EgressProxy | None = None,
        named_tcp: TcpEgressBroker | None = None,
    ) -> None:
        """Install exactly one mode whose enforcement already owns grant state."""
        if (http is None) == (named_tcp is None):
            raise ValueError("HTTP and named TCP enforcement are mutually exclusive")
        enforcement = http if http is not None else named_tcp
        assert enforcement is not None
        grants = enforcement.network_grants
        if grants is None:
            raise ValueError("enforcement has no owned network grants")
        if not enforcement.network_control_available:
            raise ValueError("enforcement is not serving on this caller's loop")
        _, snapshots = grants._observe()
        if not snapshots or any(snapshot.closed for snapshot in snapshots.values()):
            raise ValueError("enforcement requires a live grant generation")
        with self._lock:
            previous = self._binding
            if previous is not None:
                if previous.grants is grants:
                    raise ValueError("replacement requires a fresh grant generation")
            grants._claim_control()
            self._binding = None
            try:
                if previous is not None:
                    previous.grants.close()
            except BaseException:
                with suppress(Exception):
                    grants.close()
                raise
            self._binding = _Binding(launch, grants, http, named_tcp)

    def close(self) -> None:
        """Withdraw the current generation without asserting listener shutdown."""
        with self._lock:
            binding, self._binding = self._binding, None
            if binding is not None:
                binding.grants.close()

    def capabilities(self, launch: NetworkControlLaunch) -> NetworkControlCapabilities:
        with self._lock:
            binding = self._binding
            if binding is None or binding.launch != launch or not self._available(binding):
                return NetworkControlCapabilities()
            return NetworkControlCapabilities(
                http=binding.http is not None, named_tcp=binding.named_tcp is not None
            )

    def change(self, change: NetworkGrantChange) -> NetworkGrantObservation | None:
        """Apply once at the supplied version; retries keep the original deadline."""
        with self._lock:
            try:
                binding = self._binding
                if (
                    binding is None
                    or binding.launch != change.launch
                    or not self._available(binding)
                ):
                    return None
                destination = change.destination
                if (destination.host, destination.port) != _destination(
                    destination.host, destination.port
                ):
                    return None
                status = self._status(binding, destination)
                if status is None or not status.optional:
                    return None
                if binding.accepted.get(destination) == change:
                    if destination in binding.unnotified:
                        if not binding.grants._notify_change():
                            return None
                        binding.unnotified.remove(destination)
                    return self._inspect(change.launch, destination)
                try:
                    if change.expires_at is None:
                        applied = binding.grants.revoke(
                            destination.host,
                            destination.port,
                            generation=change.generation,
                            expected_version=change.expected_version,
                        )
                    else:
                        applied = binding.grants.grant(
                            destination.host,
                            destination.port,
                            generation=change.generation,
                            expected_version=change.expected_version,
                            expires_at=change.expires_at,
                        )
                except _GrantNotificationError as error:
                    mutation = error.mutation
                    if (
                        mutation.generation is change.generation
                        and mutation.destination == (destination.host, destination.port)
                        and mutation.expected_version == change.expected_version
                        and mutation.expires_at == change.expires_at
                        and mutation.approval_id == "default"
                    ):
                        binding.accepted[destination] = change
                        binding.unnotified.add(destination)
                    return None
                if applied:
                    binding.accepted[destination] = change
                    binding.unnotified.discard(destination)
                return self._inspect(change.launch, destination)
            except Exception:
                # Mutation or notification may have succeeded before the exception.
                logger.debug("Network control change is unconfirmed", exc_info=True)
                return None

    @staticmethod
    def _available(binding: _Binding) -> bool:
        enforcement = binding.http if binding.http is not None else binding.named_tcp
        assert enforcement is not None
        try:
            return enforcement.network_control_available
        except Exception:
            logger.debug("Network enforcement availability is unknown", exc_info=True)
            return False

    def inspect(
        self, launch: NetworkControlLaunch, destination: NetworkDestination
    ) -> NetworkGrantObservation | None:
        with self._lock:
            try:
                return self._inspect(launch, destination)
            except Exception:
                logger.debug("Network enforcement observation is unknown", exc_info=True)
                return None

    def _inspect(
        self, launch: NetworkControlLaunch, destination: NetworkDestination
    ) -> NetworkGrantObservation | None:
        binding = self._binding
        if binding is None or binding.launch != launch:
            return None
        if destination in binding.unnotified:
            return None
        if (destination.host, destination.port) != _destination(
            destination.host, destination.port
        ):
            return None
        before = binding.grants.inspect(destination.host, destination.port)
        status = self._status(binding, destination, before)
        grant = binding.grants.inspect(destination.host, destination.port)
        if status is None or not status.optional or before != grant:
            return None
        remaining: Literal["none", "grant", "independent", "unknown"] = "unknown"
        deadline = None
        now = self._clock()
        if (
            grant.allowed_at_inspection
            and status.enforcing
            and (grant.access_epoch == 0 or status.traffic_stopped)
            and grant.expires_at is not None
            and now < grant.expires_at
        ):
            remaining, deadline = "grant", grant.expires_at
        elif status.traffic_stopped and not grant.allowed_at_inspection:
            remaining = "independent" if status.baseline else "none"
        return NetworkGrantObservation(
            launch=binding.launch,
            destination=destination,
            grant=grant,
            observed_at=now,
            last_change=binding.accepted.get(destination),
            remaining_access=remaining,
            effective_expires_at=deadline,
            affected_traffic_stopped=status.traffic_stopped,
        )

    @staticmethod
    def _status(
        binding: _Binding, destination: NetworkDestination, grant: GrantSnapshot | None = None
    ) -> GrantEnforcementStatus | None:
        if isinstance(destination, HttpNetworkDestination) and binding.http is not None:
            return binding.http.network_grant_status(destination.host, destination.port, grant)
        if isinstance(destination, TcpEgressRoute) and binding.named_tcp is not None:
            return binding.named_tcp.network_grant_status(destination)
        return None
