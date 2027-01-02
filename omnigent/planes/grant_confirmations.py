"""Inert portable-proof adapter to the project-owned conditional acknowledgement."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from omnigent.entities.project import is_project_owner
from omnigent.planes.grant_decisions import assess_access
from omnigent.planes.grant_operations import (
    AuthenticatedGrantActor,
    GrantCommand,
    GrantInspection,
    GrantKey,
    GrantLookup,
    GrantOperations,
    GrantReceipt,
    GrantRecord,
    NetworkIntent,
    TrustedGrantConfirmation,
    _clock_refusal,
    _lookup,
    _policy_context,
    _receipt,
    _require,
    _select_recovery_approval,
    _utc_us,
    _VerifiedRevokeEvidence,
)
from omnigent.planes.network_changes import (
    AuthenticatedProjectService,
    NetworkChangeEvidence,
    NetworkChangeReply,
    NetworkChangeRequest,
    RunnerNetworkTarget,
    TrustedClockGuarantee,
    TrustedLaunchTiming,
    WireNetworkIntent,
    _call_window,
    _checked_reply,
    _clock_sample,
    _now,
    project_intent_to_wire,
    utc_microsecond_interval,
)


@dataclass(frozen=True)
class AuthenticatedNetworkChanges:
    """Trusted service/tunnel and launch assurances, supplied outside messages.

    send uses authenticated session ingress and the exact runner tunnel in both
    deployment modes. launch_timing is retained runtime metadata for that exact
    grant and pinned approval, validated by its launch owner. It performs no I/O.
    Neither a routing header nor constructing this value authenticates anything.
    """

    service: AuthenticatedProjectService
    target: RunnerNetworkTarget
    send: Callable[[NetworkChangeRequest], Awaitable[NetworkChangeReply]]
    launch_clock: TrustedClockGuarantee | None
    launch_timing: Callable[[WireNetworkIntent], TrustedLaunchTiming | None]

    def matches(self, found: GrantLookup) -> bool:
        return (
            self.service.workspace_id == found.key.workspace_id
            and self.service.project_id == found.key.project_id
            and self.target.key == found.key
            and self.target.destination == found.destination
            and bool(self.target.owner_id)
        )


@dataclass(frozen=True)
class _PendingCall:
    record: GrantRecord
    intent: NetworkIntent
    request: NetworkChangeRequest
    start: datetime
    project_clock: TrustedClockGuarantee
    launch_clock: TrustedClockGuarantee
    timing: TrustedLaunchTiming


class RemoteGrantOperations:
    """One grant's explicit calls, using the existing project authority/CAS path.

    Keep one current attempt in this trusted caller, never a nonce from JSON.
    Callers pass current authentication and identifiers, not replies or bindings.
    No construction, import or default runtime path performs I/O.
    """

    def __init__(
        self,
        operations: GrantOperations,
        boundary: AuthenticatedNetworkChanges,
        *,
        clock: Callable[[], datetime] = _now,
        clock_guarantee: TrustedClockGuarantee | None = None,
    ) -> None:
        self._operations, self._boundary, self._clock = operations, boundary, clock
        self._clock_guarantee = clock_guarantee
        self._attempt: _PendingCall | None = None

    def _clock_refusal(self, found: GrantLookup) -> str | None:
        host = self._boundary.launch_clock
        project = self._clock_guarantee
        refusal = _clock_refusal(
            host.error_us if host else None, project.error_us if project else None
        )
        if refusal:
            return refusal
        assert project is not None
        if found.project_clock_bound_us != project.error_us:
            return "project_clock_bound_unavailable"
        if _clock_sample(self._clock, project) is None:
            return "project_clock_bound_unavailable"
        return None

    def _begin(
        self, found: GrantLookup, intent: NetworkIntent, action: str
    ) -> _PendingCall | None:
        self._attempt = None
        if not self._boundary.matches(found) or found.record is None or self._clock_refusal(found):
            return None
        project, host = self._clock_guarantee, self._boundary.launch_clock
        assert project is not None and host is not None
        start = _clock_sample(self._clock, project)
        if start is None:
            return None
        request = NetworkChangeRequest.model_validate(
            {"attempt_id": uuid4().hex, "action": action, "intent": project_intent_to_wire(intent)}
        )
        timing = self._boundary.launch_timing(request.intent)
        window = _call_window(start, start, project)
        if (
            not isinstance(timing, TrustedLaunchTiming)
            or timing.intent != request.intent
            or timing.project_clock != project
            or window is None
            or _call_window(start, start, host) is None
            or not host.valid_from_us <= window[0] <= window[1] <= host.valid_until_us
        ):
            return None
        call = _PendingCall(found.record, intent, request, start, project, host, timing)
        self._attempt = call
        return call

    def _verify(
        self, call: _PendingCall, reply: NetworkChangeReply
    ) -> NetworkChangeEvidence | None:
        if self._attempt is not call:
            return None
        end = _clock_sample(self._clock, call.project_clock)
        if end is None:
            return None
        window = _call_window(call.start, end, call.project_clock)
        host_window = _call_window(call.start, end, call.launch_clock)
        if (
            window is None
            or host_window is None
            or not call.launch_clock.valid_from_us
            <= window[0]
            <= window[1]
            <= call.launch_clock.valid_until_us
        ):
            return None
        checked = _checked_reply(call.request, reply, call.start, end, call.project_clock)
        evidence = checked.evidence
        if checked.outcome != "observed" or evidence is None:
            return None
        if not (
            call.launch_clock.valid_from_us
            <= evidence.observed_earliest
            <= evidence.observed_latest
            <= call.launch_clock.valid_until_us
        ):
            return None
        return evidence

    def _confirmation(
        self, call: _PendingCall, evidence: NetworkChangeEvidence
    ) -> TrustedGrantConfirmation | None:
        lower = upper = None
        if call.intent.expires_at is not None:
            if (
                evidence.effective_expires_at is None
                or call.timing.expiry_earliest_ns is None
                or call.timing.expiry_latest_ns is None
            ):
                return None
            # The wire already carries a conservative lower expiry. Never widen it again.
            lower = _utc_us(evidence.effective_expires_at)
            try:
                _, upper = utc_microsecond_interval(
                    call.timing.expiry_earliest_ns, call.timing.expiry_latest_ns
                )
            except ValueError:
                return None
            if not (
                lower <= upper <= _utc_us(call.intent.expires_at)
                and upper <= call.launch_clock.valid_until_us
            ):
                return None
        elif (
            call.timing.expiry_earliest_ns is not None or call.timing.expiry_latest_ns is not None
        ):
            return None
        return TrustedGrantConfirmation(
            call.intent,
            evidence.resulting_version,
            "removed" if call.intent.expires_at is None else "enforced",
            lower,
            upper,
            call.launch_clock.error_us,
            evidence.remaining_access == "independent",
        )

    async def _send(self, call: _PendingCall) -> NetworkChangeEvidence | None:
        try:
            reply = await self._boundary.send(call.request)
        except (TimeoutError, ConnectionError, NotImplementedError, ValueError):
            return None
        if not isinstance(reply, NetworkChangeReply):
            return None
        return self._verify(call, reply)

    async def apply_pending(
        self,
        actor: AuthenticatedGrantActor,
        key: GrantKey,
        operation_id: str,
        ack_operation_id: str,
        *,
        retry: bool = False,
    ) -> GrantReceipt | None:
        operations = self._operations
        found = operations._pending(actor, key, operation_id, ack_operation_id, retry=retry)
        if found is None:
            return None
        if found.receipt is not None:
            return found.receipt
        record = found.record
        assert record is not None and record.intent is not None
        _require(not record.requires_withdrawal, "withdrawal_required")
        if record.status == "approved":
            _require(assess_access(_policy_context(found), None).authorized, "authority_lost")
        if not self._boundary.matches(found):
            return None
        refusal = self._clock_refusal(found)
        if refusal:
            self._attempt = None
            if record.status != "revoking":
                _require(False, refusal)
            pending = operations._reserve_untimed_withdrawal(
                actor, found, ack_operation_id, refusal
            )
            if not retry:
                request = NetworkChangeRequest(
                    attempt_id=uuid4().hex,
                    action="apply",
                    intent=project_intent_to_wire(record.intent),
                )
                with suppress(TimeoutError, ConnectionError, NotImplementedError, ValueError):
                    await self._boundary.send(request)
            return pending
        call = self._begin(found, record.intent, "inspect" if retry else "apply")
        if call is None:
            return None
        evidence = await self._send(call)
        if evidence is None:
            return None
        confirmation = self._confirmation(call, evidence)
        if confirmation is None:
            return None
        return operations.confirm(
            actor,
            key,
            operation_id,
            ack_operation_id,
            confirmation,
            expected_record=call.record,
            attempt_is_current=lambda: self._attempt is call,
            expected_project_clock_bound_us=call.project_clock.error_us,
        )

    async def inspect(self, actor: AuthenticatedGrantActor, key: GrantKey) -> GrantInspection:
        operations = self._operations
        found = _lookup(operations._store, actor, key, "inspect")
        record = found.record
        confirmation = None
        if record is not None and record.intent is not None:
            call = self._begin(found, record.intent, "inspect")
            if call is not None:
                evidence = await self._send(call)
                if evidence is not None:
                    confirmation = self._confirmation(call, evidence)
        return operations.inspect(actor, key, reply=confirmation)

    async def recover_revoke(
        self, actor: AuthenticatedGrantActor, command: GrantCommand
    ) -> GrantReceipt | None:
        operations = self._operations
        _require(command.action == "recover_revoke", "invalid_action")
        found = _lookup(operations._store, actor, command.key, command.operation_id)
        _require(command.actor == actor.actor.key, "actor_mismatch")
        saved = _receipt(found, command)
        if saved is not None:
            return saved
        record = found.record
        _require(
            record is not None
            and record.status == "revoking"
            and record.pending_operation is not None
            and record.approval_intent is not None,
            "no_pending_withdrawal",
        )
        assert (
            record is not None
            and record.approval_intent is not None
            and record.pending_operation is not None
        )
        _require(
            command.actor == record.request.requester
            or (
                is_project_owner(found.current.project, command.actor.principal_id)
                and command.actor.session_id is None
            ),
            "cannot_revoke",
        )
        _require(
            command.expected_revision == record.revision
            and command.expected_pending_operation == record.pending_operation,
            "stale_recovery",
        )
        approval = _select_recovery_approval(
            record, provider_version=command.expected_provider_version
        )
        call = self._begin(found, approval, "inspect")
        if call is None:
            return None
        evidence = await self._send(call)
        if evidence is None or self._confirmation(call, evidence) is None:
            return None
        return operations._execute(
            actor,
            command,
            recovery=_VerifiedRevokeEvidence(
                record.revision,
                record.pending_operation,
                call.intent,
                evidence.resulting_version,
                call.record,
                call.project_clock.error_us,
                lambda: self._attempt is call,
            ),
        )
