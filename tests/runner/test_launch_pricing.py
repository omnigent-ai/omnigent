"""Runner acknowledgements keep accounting attached to its original worker."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from omnigent.launch_pricing import HarnessInvocation, LaunchPricingIdentity
from omnigent.runner.launch_pricing import RunnerLaunchPricing
from omnigent.runtime.harnesses.process_manager import _HarnessHttpClient


@pytest.mark.parametrize("first_result", ["accepted", "timeout", "unsupported", "malformed"])
async def test_acknowledgement_failure_preserves_the_invocation_for_retry(
    first_result: str,
) -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    session_id, admission_id, context_id = "pricing-session", uuid4().hex, uuid4().hex
    request = httpx.Request("POST", "https://example.test/launch-pricing")
    accepted = httpx.Response(200, json={"context_id": context_id}, request=request)
    first = {
        "accepted": accepted,
        "timeout": httpx.ReadTimeout("Acknowledgement was lost"),
        "unsupported": httpx.Response(404, request=request),
        "malformed": httpx.Response(
            200, json={"context_id": "invalid", "historical_before": "2"}, request=request
        ),
    }[first_result]
    server.post.side_effect = [first, accepted]
    async with _HarnessHttpClient() as worker:
        invocation = HarnessInvocation(
            uuid4().hex, 1, LaunchPricingIdentity(harness="claude-sdk", provider_name="original")
        )
        worker.launch_pricing_invocation = invocation
        assert await pricing.context_for(session_id, worker) is None
        server.post.assert_not_awaited()
        pricing.bind_admission(session_id, admission_id)
        assert await pricing.context_for(session_id, worker) == (
            context_id if first_result == "accepted" else None
        )
        assert worker.launch_pricing_invocation is invocation
        assert await pricing.context_for(session_id, worker) == context_id
        assert await pricing.context_for(session_id, worker) == context_id
    expected_calls = 1 if first_result == "accepted" else 2
    assert server.post.await_count == expected_calls
    for call in server.post.await_args_list:
        assert call.args == (f"/v1/sessions/{session_id}/launch-pricing",)
        assert call.kwargs == {
            "json": {
                "admission_id": admission_id,
                "invocation_id": invocation.id,
                "sequence": 1,
                "identity": invocation.identity.model_dump(mode="json"),
                "baseline": {},
            },
            "timeout": 3.0,
        }


@pytest.mark.parametrize(
    ("order", "history_boundary"),
    [
        ("original-first", None),
        ("replacement-first", "2"),
        ("replacement-first", None),
        ("replacement-first", True),
        ("replacement-first", str(2**63)),
        ("replacement-first", "0"),
        ("replacement-first", "1"),
        ("replacement-first", " 2"),
        ("replacement-first", "02"),
    ],
)
async def test_reconnect_and_replacement_preserve_worker_contexts(
    order: str, history_boundary: object
) -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    session_id = "pricing-session"
    contexts = [uuid4().hex for _ in range(3)]
    request = httpx.Request("POST", "https://example.test/launch-pricing")
    replacement_first = order == "replacement-first"
    negotiated = history_boundary == "2"
    original_accepted = not replacement_first or negotiated
    scripted = [(200, contexts[1], history_boundary)] if replacement_first else []
    scripted.append((200 if original_accepted else 409, contexts[0], None))
    if not original_accepted:
        scripted.append((200, contexts[0], None))
    if not replacement_first:
        scripted.append((200, contexts[1], None))
    scripted.append((200, contexts[2], "1"))
    server.post.side_effect = [
        httpx.Response(
            status,
            json=(
                {
                    "context_id": context,
                    **({"historical_before": boundary} if boundary is not None else {}),
                }
                if status == 200
                else {"detail": "a newer invocation was already reported"}
            ),
            request=request,
        )
        for status, context, boundary in scripted
    ]
    async with (
        _HarnessHttpClient() as original,
        _HarnessHttpClient() as replacement,
        _HarnessHttpClient() as restarted,
    ):
        original.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex, 1, LaunchPricingIdentity(harness="claude-sdk", provider_name="original")
        )
        replacement.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex,
            2,
            LaunchPricingIdentity(harness="claude-sdk", provider_name="replacement"),
        )
        restarted.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex,
            1 if replacement_first and original_accepted else 3,
            LaunchPricingIdentity(harness="claude-sdk", provider_name="restarted"),
        )
        pricing.bind_admission(session_id, uuid4().hex)
        if replacement_first:
            assert await pricing.context_for(session_id, replacement) == contexts[1]
        assert await pricing.context_for(session_id, original) == (
            contexts[0] if original_accepted else None
        )
        pricing.bind_admission(session_id, None)
        assert await pricing.context_for(session_id, original) is None
        new_admission = uuid4().hex
        pricing.bind_admission(session_id, new_admission)
        assert await pricing.context_for(session_id, original) == contexts[0]
        assert await pricing.context_for(session_id, replacement) == contexts[1]
        assert await pricing.context_for(session_id, original) == contexts[0]
        assert await pricing.context_for(session_id, restarted) == contexts[2]
        replacement.launch_pricing_invocation = None
        assert await pricing.context_for(session_id, replacement) is None
    expected_providers = ["original", "replacement", "restarted"]
    if replacement_first:
        expected_providers = ["replacement", "original"]
        if not original_accepted:
            expected_providers.append("original")
        expected_providers.append("restarted")
    assert server.post.await_count == len(expected_providers)
    reports = [call.kwargs["json"] for call in server.post.await_args_list]
    assert [report["identity"]["provider_name"] for report in reports] == expected_providers
    assert reports[0]["invocation_id"] != reports[1]["invocation_id"]
    assert [index for index, report in enumerate(reports) if report.get("historical")] == (
        [1] if replacement_first and negotiated else []
    )
    assert reports[-1]["admission_id"] == new_admission
    assert "historical" not in reports[-1]


async def test_concurrent_users_of_one_worker_share_its_acknowledgement() -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    session_id, context_id = "pricing-session", uuid4().hex
    entered, release = asyncio.Event(), asyncio.Event()

    async def acknowledge(*args: object, **kwargs: object) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(
            200,
            json={"context_id": context_id},
            request=httpx.Request("POST", "https://example.test/launch-pricing"),
        )

    server.post.side_effect = acknowledge
    async with _HarnessHttpClient() as worker:
        worker.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex, 1, LaunchPricingIdentity(harness="claude-sdk")
        )
        pricing.bind_admission(session_id, uuid4().hex)
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(pricing.context_for(session_id, worker))
            await entered.wait()
            second = tasks.create_task(pricing.context_for(session_id, worker))
            asyncio.get_running_loop().call_soon(release.set)
        assert first.result() == second.result() == context_id
    server.post.assert_awaited_once()


@pytest.mark.parametrize("change", ["disabled", "rebound", "forgotten", "forgotten-rebound"])
async def test_pending_acknowledgements_cannot_restore_a_retired_admission(change: str) -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    session_id = "pricing-session"
    first_admission, next_admission = uuid4().hex, uuid4().hex
    first_context, next_context = uuid4().hex, uuid4().hex
    entered, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reports: list[dict[str, object]] = []

    async def acknowledge(
        _path: str, *, json: dict[str, object], timeout: float
    ) -> httpx.Response:
        assert timeout == 3.0
        reports.append(json)
        if len(reports) == 1:
            entered.set()
            await release.wait()
            context = first_context
        else:
            context = next_context
        return httpx.Response(
            200,
            json={"context_id": context, "historical_before": "2"},
            request=httpx.Request("POST", "https://example.test/launch-pricing"),
        )

    class ObservedLock(asyncio.Lock):
        async def __aenter__(self) -> None:
            if self.locked():
                queued.set()
            await super().__aenter__()

    server.post.side_effect = acknowledge
    async with _HarnessHttpClient() as worker:
        invocation = HarnessInvocation(uuid4().hex, 1, LaunchPricingIdentity(harness="claude-sdk"))
        worker.launch_pricing_invocation = invocation
        pricing.bind_admission(session_id, first_admission)
        key = (session_id, invocation.id)
        pricing._locks[key] = ObservedLock()
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(pricing.context_for(session_id, worker))
            await entered.wait()
            waiting = tasks.create_task(pricing.context_for(session_id, worker))
            await queued.wait()
            if change.startswith("forgotten"):
                pricing.forget_session(session_id)
            if change.endswith("rebound"):
                pricing.bind_admission(session_id, next_admission)
            elif change == "disabled":
                pricing.bind_admission(session_id, None)
            release.set()
        assert pending.result() is None
        assert waiting.result() == (next_context if change == "rebound" else None)
        assert first_context not in pricing._accepted.values()
        assert not any("historical" in report for report in reports)
        if change in {"disabled", "forgotten"}:
            assert not pricing._history_before
        if change == "forgotten":
            assert not pricing._accepted and not pricing._locks
            assert not pricing._admissions and not pricing._lifetimes
        if change == "forgotten-rebound":
            assert not pricing._accepted and len(reports) == 1
            assert await pricing.context_for(session_id, worker) == next_context
        assert [report["admission_id"] for report in reports] == (
            [first_admission, next_admission] if change.endswith("rebound") else [first_admission]
        )
        if change.endswith("rebound"):
            assert reports[0]["invocation_id"] == reports[1]["invocation_id"] == invocation.id
