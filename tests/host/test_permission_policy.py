"""``host.permission_policy``: the host reports which permission modes a harness's admin
policy forbids, so the New Chat picker can grey them out."""

from __future__ import annotations

import asyncio
import json

import pytest

from omnigent.host.frames import (
    CAP_PERMISSION_POLICY,
    HOST_CAPABILITIES,
    HostPermissionPolicyFrame,
    HostPermissionPolicyResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.permission_policy import HostPermissionPolicies

_FORBIDDEN = {"full-access": "Your Genie admin policy doesn't allow full access"}


@pytest.mark.parametrize(
    "frame",
    [
        HostPermissionPolicyFrame("p", "genie"),
        HostPermissionPolicyResultFrame("p", "ok", forbidden_modes=_FORBIDDEN),
        HostPermissionPolicyResultFrame("p", "ok"),
        HostPermissionPolicyResultFrame("p", "failed", error="the policy probe failed"),
    ],
)
def test_permission_policy_frames_round_trip(frame) -> None:
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_this_host_build_advertises_the_permission_policy() -> None:
    assert CAP_PERMISSION_POLICY in HOST_CAPABILITIES


@pytest.mark.parametrize(
    "forbidden_modes",
    [
        "full-access",
        {"full-access": 1},
        {f"mode-{i}": "reason" for i in range(100)},
        {"full-access": "r" * 1000},
    ],
)
def test_a_malformed_result_fails_for_its_request(forbidden_modes: object) -> None:
    frame = decode_host_frame(
        json.dumps(
            {
                "kind": "host.permission_policy_result",
                "request_id": "p",
                "status": "ok",
                "forbidden_modes": forbidden_modes,
            }
        )
    )
    assert isinstance(frame, HostPermissionPolicyResultFrame)
    assert (frame.request_id, frame.status, frame.forbidden_modes) == ("p", "failed", {})


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class TestHostPermissionPolicies:
    async def test_a_harness_without_a_policy_reader_forbids_nothing(self) -> None:
        async def probe() -> dict[str, str] | None:
            raise AssertionError("only Genie is probed")

        policies = HostPermissionPolicies(probe=probe)
        assert await policies.forbidden_modes("codex-native") == {}

    async def test_genie_is_probed_once_while_the_answer_is_fresh(self) -> None:
        calls = 0

        async def probe() -> dict[str, str] | None:
            nonlocal calls
            calls += 1
            return dict(_FORBIDDEN)

        clock = _Clock()
        policies = HostPermissionPolicies(probe=probe, ttl_s=30.0, clock=clock)
        assert await policies.forbidden_modes("genie") == _FORBIDDEN
        clock.now += 29
        assert await policies.forbidden_modes("genie") == _FORBIDDEN
        assert calls == 1
        clock.now += 2
        assert await policies.forbidden_modes("genie") == _FORBIDDEN
        assert calls == 2

    async def test_concurrent_requests_share_one_probe(self) -> None:
        release = asyncio.Event()
        calls = 0

        async def probe() -> dict[str, str] | None:
            nonlocal calls
            calls += 1
            await release.wait()
            return dict(_FORBIDDEN)

        policies = HostPermissionPolicies(probe=probe)
        waiters = [asyncio.create_task(policies.forbidden_modes("genie")) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*waiters) == [_FORBIDDEN] * 3
        assert calls == 1

    async def test_an_unread_policy_is_unknown_and_not_probed_again_at_once(self) -> None:
        calls = 0

        async def probe() -> dict[str, str] | None:
            nonlocal calls
            calls += 1
            return None

        policies = HostPermissionPolicies(probe=probe)
        assert await policies.forbidden_modes("genie") is None
        assert await policies.forbidden_modes("genie") is None
        assert calls == 1

    async def test_a_cancelled_request_leaves_the_probe_for_the_next(self) -> None:
        release = asyncio.Event()

        async def probe() -> dict[str, str] | None:
            await release.wait()
            return dict(_FORBIDDEN)

        policies = HostPermissionPolicies(probe=probe)
        first = asyncio.create_task(policies.forbidden_modes("genie"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(policies.forbidden_modes("genie"))
        release.set()
        assert await second == _FORBIDDEN
