"""Inactive dispatch over the existing local binding and synthetic provider scenario."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route

import omnigent.runner.network_changes as dispatch
from omnigent.host.grant_binding import LaunchGrantAdapter
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.network_changes import (
    NETWORK_CHANGE_PATH,
    NetworkChangeReply,
    NetworkChangeRequest,
    RunnerNetworkTarget,
    TrustedClockGuarantee,
    TrustedLaunchTiming,
    _utc_us,
    project_intent_to_wire,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    RequestFrame,
    ResponseBodyFrame,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.serve import dispatch_via_asgi
from tests.host.test_grant_binding import HTTP, _scenario


@pytest.fixture
async def launch():
    registry = dispatch.NetworkChangeLaunchRegistry()
    owners, releases = [], []

    async def make(generation="generation-1"):
        state = _scenario(HTTP)
        destination = replace(
            state.target.destination,
            launch=replace(state.target.destination.launch, generation=generation),
        )
        state.target = replace(state.target, destination=destination)
        state.intent = replace(state.intent, destination=destination)
        state.adapter = LaunchGrantAdapter(
            state.target, state.provider, state.clock, lambda: state.reading
        )
        target = RunnerNetworkTarget(state.target.key, destination, "owner")
        host_clock = TrustedClockGuarantee(
            250_000,
            _utc_us(state.reading.wall - timedelta(seconds=1)),
            _utc_us(state.reading.wall + timedelta(seconds=60)),
        )
        project_clock = replace(host_clock, error_us=0)
        clock_threads, retired = [], []

        def clock():
            clock_threads.append(get_ident())
            return state.reading.wall

        def retire():
            retired.append(get_ident())
            state.provider.grants.close()

        owner = dispatch.RetainedNetworkChangeOwner(
            target,
            state.target.generation,
            state.adapter,
            clock=clock,
            clock_guarantee=host_clock,
            retire=retire,
        )
        owners.append(owner)

        async def retain(original):
            binding = await to_thread_joined(state.adapter.bind, original)
            expiry = (
                (None, None)
                if binding.change.expires_at is None
                else await to_thread_joined(state.adapter._utc_interval, binding.change.expires_at)
            )
            timing = TrustedLaunchTiming(
                project_intent_to_wire(original),
                project_clock,
                None if expiry[0] is None else expiry[0] * 1000,
                None if expiry[1] is None else expiry[1] * 1000,
            )
            owner.retain(original, binding, timing)
            return binding

        binding = await retain(state.intent)
        request = NetworkChangeRequest(
            attempt_id="first", action="apply", intent=project_intent_to_wire(state.intent)
        )
        return SimpleNamespace(
            state=state,
            owner=owner,
            target=target,
            request=request,
            retain=retain,
            binding=binding,
            clock_threads=clock_threads,
            retired=retired,
        )

    def delay(bundle):
        entered, release = Event(), Event()
        releases.append(release)
        original = bundle.state.provider.change
        calls = []

        def change(command):
            calls.append(get_ident())
            entered.set()
            assert release.wait(5), "test did not release the synthetic provider"
            return original(command)

        bundle.state.provider.change = change
        return entered, release, calls

    try:
        yield SimpleNamespace(registry=registry, make=make, delay=delay)
    finally:
        for release in releases:
            release.set()
        await registry.close()
        await asyncio.gather(*(owner.close() for owner in owners))


def request_for(command, *, protected=True, body=None):
    async def receive():
        return {
            "type": "http.request",
            "more_body": False,
            "body": command.model_dump_json().encode() if body is None else body,
        }

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": NETWORK_CHANGE_PATH,
            "headers": [],
            "client": ("tunnel" if protected else "127.0.0.1", 0),
        },
        receive,
    )


def reply_from(response):
    return NetworkChangeReply.model_validate_json(response.body)


async def test_gate_precedes_authentication_parsing_and_registry_work(launch):
    bundle = await launch.make()

    def forbidden(*args):
        pytest.fail("disabled or unprotected ingress performed work")

    handler = dispatch.network_change_handler(
        launch.registry, authenticated_launch=forbidden, take_apply_right=forbidden
    )
    response = await handler(request_for(bundle.request, body=b"not JSON"))
    assert response.status_code == 404
    handler = dispatch.network_change_handler(
        launch.registry, enabled=lambda: True, authenticated_launch=forbidden
    )
    assert (await handler(request_for(bundle.request, protected=False))).status_code == 403
    assert bundle.clock_threads == bundle.state.provider.changes == []


async def test_missing_context_retained_state_and_old_version_never_dispatch(launch):
    bundle = await launch.make()
    handler = dispatch.network_change_handler(
        launch.registry, enabled=lambda: True, authenticated_launch=lambda _: None
    )
    assert (await handler(request_for(bundle.request))).status_code == 403
    handler = dispatch.network_change_handler(
        launch.registry, enabled=lambda: True, authenticated_launch=lambda _: bundle.target
    )
    assert reply_from(await handler(request_for(bundle.request))).outcome == "unconfirmed"
    launch.registry.register(bundle.owner)
    unrelated = bundle.request.model_copy(
        update={"intent": replace(bundle.request.intent, operation_id="not-retained")}
    )
    assert reply_from(await handler(request_for(unrelated))).outcome == "unconfirmed"
    old = bundle.request.model_dump_json().replace('"version":2', '"version":1').encode()
    assert (await handler(request_for(bundle.request, body=old))).status_code == 501
    assert bundle.clock_threads == bundle.state.provider.changes == []
    await launch.registry.close()
    assert launch.registry.lookup(bundle.target) is None
    assert bundle.retired and bundle.retired[0] != get_ident()
    with pytest.raises(ValueError, match="closed or occupied"):
        launch.registry.register(bundle.owner)


async def test_protected_dispatch_keeps_original_intent_and_replays_inspect_only(launch):
    bundle = await launch.make()
    launch.registry.register(bundle.owner)
    rights = []

    def winner(request, original):
        rights.append(original)
        assert original is bundle.state.intent
        assert original.last_acknowledged_version == 0
        return True

    handler = dispatch.network_change_handler(
        launch.registry,
        enabled=lambda: True,
        authenticated_launch=lambda _: bundle.target,
        take_apply_right=winner,
    )
    app = Starlette(routes=[Route(NETWORK_CHANGE_PATH, handler, methods=["POST"])])
    frames = []
    bundle.state.provider.mode = "timeout_after"

    async def send_text(data):
        frames.append(decode_frame(data))

    await dispatch_via_asgi(
        app,
        RequestFrame("call", "POST", NETWORK_CHANGE_PATH, body=bundle.request.model_dump_json()),
        send_text,
    )
    reply = NetworkChangeReply.model_validate_json(
        "".join(frame.body for frame in frames if isinstance(frame, ResponseBodyFrame))
    )
    assert reply.outcome == "unconfirmed"
    bundle.state.provider.mode = "normal"
    replay = bundle.request.model_copy(update={"attempt_id": "replay"})
    response = await handler(request_for(replay))
    assert reply_from(response).outcome == "observed"
    assert rights == [bundle.state.intent]
    assert len(bundle.state.provider.changes) == 1
    assert all(identity != get_ident() for identity in bundle.clock_threads)


@pytest.mark.parametrize("abandon", ["cancel", "timeout"])
async def test_abandoned_provider_work_is_retained_without_queuing_replays(
    launch, monkeypatch, abandon
):
    bundle = await launch.make()
    launch.registry.register(bundle.owner)
    entered, release, calls = launch.delay(bundle)
    if abandon == "timeout":
        monkeypatch.setattr(dispatch, "NETWORK_CHANGE_TIMEOUT", 0)
    caller = asyncio.create_task(
        bundle.owner.dispatch(bundle.target, bundle.request, lambda _: True)
    )
    assert await to_thread_joined(entered.wait, 5)
    if abandon == "cancel":
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
    else:
        assert (await caller).outcome == "unconfirmed"
    active = bundle.owner._active
    assert active is not None and not active.done()
    assert (await bundle.owner.dispatch(bundle.target, bundle.request)).outcome == "unconfirmed"
    assert len(calls) == 1 and calls[0] != get_ident()
    release.set()
    await asyncio.shield(active)
    monkeypatch.setattr(dispatch, "NETWORK_CHANGE_TIMEOUT", 5)
    replay = await bundle.owner.dispatch(
        bundle.target, bundle.request, lambda _: pytest.fail("replay right")
    )
    assert replay.outcome == "observed" and len(calls) == 1


async def test_replacement_invalidates_before_waiting_for_submitted_work(launch):
    old = await launch.make()
    new = await launch.make("generation-2")
    launch.registry.register(old.owner)
    entered, release, calls = launch.delay(old)
    handler = dispatch.network_change_handler(
        launch.registry,
        enabled=lambda: True,
        authenticated_launch=lambda _: old.target,
        take_apply_right=lambda *_: True,
    )
    caller = asyncio.create_task(handler(request_for(old.request)))
    assert await to_thread_joined(entered.wait, 5)
    replacing = asyncio.create_task(launch.registry.replace(new.owner))
    # A completed loop callback follows replacement's synchronous invalidation.
    ready = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(ready.set_result, None)
    await ready
    assert launch.registry.lookup(old.target) is None
    assert launch.registry.lookup(new.target) is None
    assert old.retired == [] and not replacing.done()
    with pytest.raises(ValueError, match="closed or occupied"):
        launch.registry.register(new.owner)
    assert (await old.owner.dispatch(old.target, old.request)).outcome == "unconfirmed"
    release.set()
    assert reply_from(await caller).outcome == "unconfirmed"
    await replacing
    assert launch.registry.lookup(new.target) is new.owner
    assert old.retired and old.retired[0] != get_ident() and len(calls) == 1


@pytest.mark.parametrize("applied", [False, True], ids=["crash-before-send", "crash-after-send"])
async def test_crash_replay_can_only_inspect_retained_state(launch, applied):
    bundle = await launch.make()
    if applied:
        assert (
            await bundle.owner.dispatch(bundle.target, bundle.request, lambda _: True)
        ).outcome == "observed"
    reply = await bundle.owner.dispatch(bundle.target, bundle.request)
    assert reply.outcome == ("observed" if applied else "unconfirmed")
    assert len(bundle.state.provider.changes) == int(applied)
    restarted = await launch.make("generation-2")
    assert (await restarted.owner.dispatch(bundle.target, bundle.request)).outcome == "unconfirmed"


@pytest.mark.parametrize(
    "acknowledged", [False, True], ids=["absent-at-zero", "prior-grant-at-one"]
)
async def test_authorized_withdrawal_fences_delayed_initial_apply_or_renewal(launch, acknowledged):
    bundle = await launch.make()
    original = bundle.state.intent
    if acknowledged:
        assert (
            await bundle.owner.dispatch(bundle.target, bundle.request, lambda _: True)
        ).outcome == "observed"
        delayed = replace(original, operation_id="renew", request_id="renewal", expected_version=1)
        delayed_binding = await bundle.retain(delayed)
    else:
        delayed_binding = bundle.binding
    version = int(acknowledged)
    withdrawal = replace(
        original, operation_id="withdraw", expected_version=version, expires_at=None
    )
    await bundle.retain(withdrawal)
    request = bundle.request.model_copy(update={"intent": project_intent_to_wire(withdrawal)})
    reply = await bundle.owner.dispatch(
        bundle.target, request, lambda intent: intent == withdrawal
    )
    assert reply.outcome == "observed" and reply.evidence.resulting_version == version + 1
    accepted = bundle.state.provider.accepted
    await to_thread_joined(bundle.state.provider.change, delayed_binding.change)
    assert bundle.state.provider.accepted == accepted
    snapshot = bundle.state.provider.grants.inspect(HTTP.host, HTTP.port)
    assert snapshot.version == version + 1 and not snapshot.allowed_at_inspection


async def test_crash_before_withdrawal_send_remains_unconfirmed(launch):
    bundle = await launch.make()
    withdrawal = replace(bundle.state.intent, operation_id="withdraw", expires_at=None)
    await bundle.retain(withdrawal)
    request = bundle.request.model_copy(update={"intent": project_intent_to_wire(withdrawal)})
    assert (await bundle.owner.dispatch(bundle.target, request)).outcome == "unconfirmed"
    assert bundle.state.provider.changes == []
    assert bundle.state.provider.grants.inspect(HTTP.host, HTTP.port).version == 0
