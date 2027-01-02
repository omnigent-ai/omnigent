"""Inactive runner ingress and retained launch owner; nothing mounts or registers it.

Activation requires verified protected ingress and a winner-only project commit
handoff. A receipt, request flag or reconstructed process cannot supply that right.
Provider completion/retirement bounds and exact-generation traffic cleanup require
separate verification before activation. In particular,
withdrawal of an absent approval must CAS k -> k+1 to fence a delayed apply at k.
Timeout and cancellation never prove submitted work stopped or traffic closed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from omnigent.host.grant_binding import LaunchGrantAdapter
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.grant_operations import (
    MAX_REQUEST_IDS,
    GrantKey,
    NetworkIntent,
    TrustedHostBinding,
    _binding_matches,
)
from omnigent.planes.network_changes import (
    NETWORK_CHANGE_BYTES,
    NETWORK_CHANGE_TIMEOUT,
    LaunchNetworkChangeReceiver,
    NetworkChangeEvidence,
    NetworkChangeReply,
    NetworkChangeRequest,
    RunnerNetworkTarget,
    TrustedClockGuarantee,
    TrustedLaunchTiming,
    UnsupportedNetworkChangeVersion,
    _clock_sample,
    _reply,
    _require_wire_version,
    project_intent_to_wire,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class _RetainedCommand:
    original: NetworkIntent
    binding: TrustedHostBinding
    timing: TrustedLaunchTiming


class RetainedNetworkChangeOwner:
    """One explicitly retained launch lifetime, implementing NetworkChangeLaunchOwner.

    All lifecycle/dispatch methods belong to one event loop. Blocking binding,
    clock, provider and evidence work runs through the existing thread helper.
    The trusted producer supplies already prepared bindings and timing metadata;
    neither ingress nor a retry binds a command reconstructed from wire JSON.
    """

    def __init__(
        self,
        target: RunnerNetworkTarget,
        generation: object,
        adapter: LaunchGrantAdapter,
        *,
        clock: Callable[[], datetime],
        clock_guarantee: TrustedClockGuarantee | None,
        retire: Callable[[], None],
    ) -> None:
        if not target.owner_id or generation is None:
            raise ValueError("Verified launch owner and generation required")
        self.target, self.generation = target, generation
        self._adapter, self._clock, self._guarantee = adapter, clock, clock_guarantee
        self._retire = retire
        self._commands: dict[str, _RetainedCommand] = {}
        self._attempted: set[str] = set()
        self._withdrawing = False
        self._valid = True
        self._active: asyncio.Task[NetworkChangeReply] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._sample: datetime | None = None
        self._take_apply_right: Callable[[NetworkIntent], bool] | None = None

    def retain(
        self, original: NetworkIntent, binding: TrustedHostBinding, timing: TrustedLaunchTiming
    ) -> None:
        """Retain trusted producer state, including the complete original project intent."""
        if (
            not self._valid
            or original.key != self.target.key
            or original.destination != self.target.destination
            or not _binding_matches(binding, original)
            or binding.change.generation is not self.generation
            or timing.intent != project_intent_to_wire(original)
        ):
            raise ValueError("Unrelated retained launch command")
        retained = _RetainedCommand(original, binding, timing)
        saved = self._commands.get(original.operation_id)
        if saved is not None:
            if saved != retained:
                raise ValueError("Conflicting retained operation")
            return
        approvals = sum(
            command.original.expires_at is not None for command in self._commands.values()
        )
        if original.expires_at is not None:
            if self._withdrawing or approvals >= MAX_REQUEST_IDS:
                raise ValueError("Retained approval history is closed or full")
        elif self._withdrawing:
            raise ValueError("Retained withdrawal capacity exhausted")
        self._commands[original.operation_id] = retained
        self._withdrawing |= original.expires_at is None

    def timing_for(self, request: NetworkChangeRequest) -> TrustedLaunchTiming | None:
        command = self._commands.get(request.intent.operation_id)
        if not self._valid or command is None or command.timing.intent != request.intent:
            return None
        return command.timing

    def invalidate(self) -> None:
        """Fence the generation immediately, without waiting on a provider lock."""
        self._valid = False

    async def close(self) -> None:
        self.invalidate()
        if self._closing is None:
            self._closing = asyncio.create_task(self._finish_close())
            self._closing.add_done_callback(_observe_completion)
        await asyncio.shield(self._closing)

    async def _finish_close(self) -> None:
        if self._active is not None:
            await asyncio.gather(self._active, return_exceptions=True)
        try:
            await to_thread_joined(self._adapter.retire)
        finally:
            await to_thread_joined(self._retire)

    async def dispatch(
        self,
        authenticated_launch: RunnerNetworkTarget,
        request: NetworkChangeRequest,
        take_apply_right: Callable[[NetworkIntent], bool] | None = None,
    ) -> NetworkChangeReply:
        if (
            authenticated_launch != self.target
            or self.timing_for(request) is None
            or (self._active is not None and not self._active.done())
        ):
            return _reply(request, "unconfirmed")
        # Retain the task after timeout/disconnect; never queue a second provider call.
        self._active = asyncio.create_task(self._dispatch(request, take_apply_right))
        self._active.add_done_callback(_observe_completion)
        try:
            async with asyncio.timeout(NETWORK_CHANGE_TIMEOUT):
                return await asyncio.shield(self._active)
        except TimeoutError:
            return _reply(request, "unconfirmed")

    async def _dispatch(
        self,
        request: NetworkChangeRequest,
        take_apply_right: Callable[[NetworkIntent], bool] | None,
    ) -> NetworkChangeReply:
        self._sample = await to_thread_joined(_clock_sample, self._clock, self._guarantee)
        if not self._valid:
            return _reply(request, "unconfirmed")
        self._take_apply_right = take_apply_right
        receiver = LaunchNetworkChangeReceiver(
            self, clock=self._sampled_clock, clock_guarantee=self._guarantee
        )
        try:
            reply = await receiver.receive(self.target, request)
            return reply if self._valid else _reply(request, "unconfirmed")
        finally:
            self._take_apply_right = None

    def _sampled_clock(self) -> datetime:
        if self._sample is None:
            raise ValueError("Trusted clock sample unavailable")
        return self._sample

    async def receive(self, request: NetworkChangeRequest) -> NetworkChangeReply:
        return await self._receive(request, apply=True)

    async def inspect_sandbox_network_change(
        self, request: NetworkChangeRequest
    ) -> NetworkChangeReply:
        return await self._receive(request, apply=False)

    async def _receive(self, request: NetworkChangeRequest, *, apply: bool) -> NetworkChangeReply:
        command = self._commands.get(request.intent.operation_id)
        if (
            asyncio.current_task() is not self._active
            or self.timing_for(request) is None
            or command is None
        ):
            return _reply(request, "unconfirmed")
        mutate = (
            apply
            and (not self._withdrawing or command.original.expires_at is None)
            and command.original.operation_id not in self._attempted
            and self._take_apply_right is not None
            and self._take_apply_right(command.original) is True
        )
        if mutate:
            # Consume before submission, including an abandoned or uncertain send.
            self._attempted.add(command.original.operation_id)
        reply, self._sample = await to_thread_joined(self._observe, request, command, mutate)
        return reply if self._valid else _reply(request, "unconfirmed")

    def _observe(
        self, request: NetworkChangeRequest, command: _RetainedCommand, mutate: bool
    ) -> tuple[NetworkChangeReply, datetime | None]:
        reply = _reply(request, "unconfirmed")
        try:
            if self._valid:
                observation = (
                    self._adapter.apply_sandbox_network_change(command.original, command.binding)
                    if mutate
                    else self._adapter.inspect_sandbox_network_change(
                        command.original, command.binding
                    )
                )
                if observation is not None and self._valid:
                    interval = self._adapter.export_observation_interval(
                        command.original, command.binding, observation
                    )
                    deadline = (
                        None
                        if interval.expires_at_us is None
                        else _EPOCH + timedelta(microseconds=interval.expires_at_us)
                    )
                    reply = NetworkChangeReply(
                        request=request,
                        outcome="observed",
                        evidence=NetworkChangeEvidence(
                            accepted=replace(request.intent, expires_at=deadline),
                            resulting_version=observation.grant.version,
                            observed_earliest=interval.earliest_us,
                            observed_latest=interval.latest_us,
                            remaining_access=observation.remaining_access,
                            effective_expires_at=deadline,
                            affected_traffic_stopped=observation.affected_traffic_stopped,
                        ),
                    )
        except (
            ArithmeticError,
            AttributeError,
            LookupError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            # No exception here proves refusal before a possible provider mutation.
            reply = _reply(request, "unconfirmed")
        after = _clock_sample(self._clock, self._guarantee)
        return reply, after


def _observe_completion(task: asyncio.Task[object]) -> None:
    if not task.cancelled():
        task.exception()


class NetworkChangeLaunchRegistry:
    """Explicit local lifecycle only; no discovery, restoration or production registration."""

    def __init__(self) -> None:
        self._owners: dict[GrantKey, RetainedNetworkChangeOwner] = {}
        self._retiring: dict[GrantKey, RetainedNetworkChangeOwner] = {}
        self._closed = False

    def register(self, owner: RetainedNetworkChangeOwner) -> None:
        key = owner.target.key
        if self._closed or key in self._owners or key in self._retiring or not owner._valid:
            raise ValueError("Launch registration is closed or occupied")
        self._owners[key] = owner

    def lookup(self, target: RunnerNetworkTarget) -> RetainedNetworkChangeOwner | None:
        owner = self._owners.get(target.key)
        return owner if owner is not None and owner.target == target and owner._valid else None

    async def replace(self, owner: RetainedNetworkChangeOwner) -> None:
        key = owner.target.key
        old = self._owners.get(key)
        if (
            self._closed
            or key in self._retiring
            or old is None
            or old.target.destination.launch == owner.target.destination.launch
            or old.generation is owner.generation
        ):
            raise ValueError("Replacement requires an existing launch and a fresh generation")
        self._owners.pop(key)
        old.invalidate()
        # Retain the tombstone even if retirement's waiter disappears or fails.
        self._retiring[key] = old
        await old.close()
        self._retiring.pop(key)
        self.register(owner)

    async def close(self) -> None:
        self._closed = True
        self._retiring.update(self._owners)
        owners = tuple(self._retiring.values())
        self._owners.clear()
        for owner in owners:
            owner.invalidate()
        await asyncio.gather(*(owner.close() for owner in owners))
        self._retiring.clear()


def network_change_handler(
    registry: NetworkChangeLaunchRegistry,
    *,
    enabled: Callable[[], bool] = lambda: False,
    authenticated_launch: Callable[[Request], RunnerNetworkTarget | None],
    take_apply_right: Callable[[Request, NetworkIntent], bool] | None = None,
) -> Callable[[Request], Awaitable[Response]]:
    """Build an unmounted handler; injected authentication reads verified context only.

    The tunnel marker identifies the existing protected ASGI transport, not a
    caller header. The context resolver must independently bind its exact launch.
    A future commit handoff may supply a right only for its immediate winning
    continuation. Omitting it makes every request inspection-only, even `apply`.
    """

    async def handle(request: Request) -> Response:
        if not enabled():
            return Response(status_code=404)
        client = request.scope.get("client")
        if client is None or client[0] != "tunnel":
            return Response(status_code=403)
        target = authenticated_launch(request)
        if target is None:
            return Response(status_code=403)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > NETWORK_CHANGE_BYTES:
                return Response(status_code=422)
            body.extend(chunk)
        try:
            _require_wire_version(body)
            command = NetworkChangeRequest.model_validate_json(body)
        except UnsupportedNetworkChangeVersion:
            return Response(status_code=501)
        except ValueError:
            return Response(status_code=422)
        owner = registry.lookup(target)
        if owner is None:
            reply = _reply(command, "unconfirmed")
        else:
            reply = await owner.dispatch(
                target,
                command,
                None
                if take_apply_right is None
                else lambda original: take_apply_right(request, original),
            )
            if (
                registry.lookup(target) is not owner
                or not enabled()
                or authenticated_launch(request) != target
            ):
                reply = _reply(command, "unconfirmed")
        return JSONResponse(reply.model_dump(mode="json"))

    return handle
