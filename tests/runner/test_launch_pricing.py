"""Runner acknowledgements keep accounting attached to its original worker."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from omnigent.harnesses.codex_native.pricing import (
    NativeCodexPricingCandidate,
    NativeCodexPricingOwner,
    NativeCodexUsageBaseline,
    NativeCodexUsageEvent,
)
from omnigent.inner.executor import RuntimeConnectionIssuer
from omnigent.launch_pricing import (
    HarnessInvocation,
    LaunchPricingIdentity,
    LaunchPricingRates,
    PricingTransport,
)
from omnigent.runner.launch_pricing import RunnerLaunchPricing
from omnigent.runtime.harnesses.process_manager import _HarnessHttpClient
from tests.harnesses.codex_native.forwarder._support import _RecordingClient, _usage_event


@pytest.mark.parametrize("outcome", ["complete", "cancelled", "error"])
@pytest.mark.parametrize("opt_in", [False, True])
async def test_worker_runtime_pricing_http_contract(outcome: str, opt_in: bool) -> None:
    from omnigent.inner.executor import ExecutorError, MockExecutor, TurnCancelled, TurnComplete
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    executor = MockExecutor()
    adapter = ExecutorAdapter(lambda: executor, session_key="session")
    app = adapter.build()
    app.state.conversation_id = "session"
    app.state.harness_auth_token = "worker-token"
    connection = adapter._runtime_connections.issue(
        harness="claude-sdk",
        session_key="session",
        pricing_transport=PricingTransport(
            "claude-sdk", "https://provider.example", "private-helper"
        ),
    )
    usage = {"input_tokens": 41, "output_tokens": 9}
    executor.enqueue_events(
        [
            {
                "complete": TurnComplete(
                    response="ok", usage=usage, runtime_connection=connection
                ),
                "cancelled": TurnCancelled(usage=usage, runtime_connection=connection),
                "error": ExecutorError(
                    message="scripted failure", usage=usage, runtime_connection=connection
                ),
            }[outcome]
        ]
    )
    challenge = "ab" * 32
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://worker.test",
            headers={"Authorization": "Bearer worker-token"},
        ) as client:
            if opt_in:
                negotiation = await client.post(
                    "/v1/sessions/session/runtime-pricing",
                    json={"version": 1, "challenge": challenge},
                )
                assert negotiation.status_code == 200, negotiation.text
                assert negotiation.json()["issuer_id"] == connection.issuer_id
            response = await client.post(
                "/v1/sessions/session/events",
                json={"type": "message", "role": "user", "content": "hello", "model": "agent"},
                headers={"x-omnigent-runtime-pricing": challenge},
            )
        assert response.status_code == 200, response.text
        import json

        events = [
            json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")
        ]
        terminal = events[-1]
        assert (
            terminal["type"]
            == {
                "complete": "response.completed",
                "cancelled": "response.cancelled",
                "error": "response.failed",
            }[outcome]
        )
        assert terminal["response"]["usage"]["input_tokens"] == 41
        assert ("runtime_pricing" in terminal) is opt_in
        assert "provider.example" not in response.text and "private-helper" not in response.text
        if opt_in:
            assert terminal["runtime_pricing"]["connection_id"].replace("-", "") == connection.id
    finally:
        await adapter.on_shutdown()


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
@pytest.mark.parametrize("peer_kind", ["matching", "old-worker", "wrong-transport", "unrequested"])
async def test_runner_removes_worker_receipts_before_forwarding(
    outcome: str, peer_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import json

    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.conftest import (
        _build_app_for_spec,
        _runner_client,
        _ScriptedHarnessClient,
        _sse,
    )
    from tests.runner.native_helpers import _harness_spec

    session_id, worker_id, context_id = uuid4().hex, uuid4().hex, uuid4().hex
    issuer = RuntimeConnectionIssuer()
    challenge = hashlib.sha256(worker_id.encode()).hexdigest()
    issuer.negotiate_pricing(challenge)
    transport = PricingTransport("claude-sdk", "https://provider.example", "private-helper")
    applied = (
        transport
        if peer_kind != "wrong-transport"
        else PricingTransport("claude-sdk", "https://other.example", "other-helper")
    )
    connection = issuer.issue(
        harness="claude-sdk", session_key=session_id, pricing_transport=applied
    )
    receipt = issuer.pricing_receipt(connection, challenge)
    assert receipt is not None
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "response"}}),
            _sse(
                {
                    "type": f"response.{outcome}",
                    "response": {
                        "id": "response",
                        "status": outcome,
                        "usage": {"input_tokens": 41, "output_tokens": 9},
                    },
                    "runtime_pricing": receipt.model_dump(mode="json"),
                }
            ),
        ]
    )
    harness.launch_pricing_invocation = HarnessInvocation(
        worker_id,
        2**32,
        LaunchPricingIdentity(harness="claude-sdk", provider_name="original"),
        transport=transport,
        requires_runtime_receipt=True,
    )

    async def negotiate(path: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        assert path == f"/v1/sessions/{session_id}/runtime-pricing"
        assert json == {"version": 1, "challenge": challenge} and timeout == 3.0
        return httpx.Response(
            404 if peer_kind == "old-worker" else 200,
            json={**json, "issuer_id": connection.issuer_id},
            request=httpx.Request("POST", "https://worker.test/runtime-pricing"),
        )

    monkeypatch.setattr(harness, "post", AsyncMock(side_effect=negotiate))
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": context_id},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    app, manager = await _build_app_for_spec(_harness_spec("claude-sdk"))
    manager._client = harness
    pricing = app.state.launch_pricing
    pricing._server_client = server
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": "agent"}
        )
        assert created.status_code == 201, created.text
        if peer_kind != "unrequested":
            pricing.bind_admission(session_id, uuid4().hex)
        try:
            response = await client.post(
                f"/v1/sessions/{session_id}/events?stream=true",
                json={"type": "message", "role": "user", "content": "hello", "agent_id": "agent"},
            )
            assert response.status_code == 200, response.text
            events = [
                json.loads(line[5:])
                for line in response.text.splitlines()
                if line.startswith("data:")
            ]
            terminal = next(
                event for event in events if event.get("type") == f"response.{outcome}"
            )
            usage = terminal["response"]["usage"]
            assert usage["input_tokens"] == 41
            assert (usage.get("launch_pricing_context_id") == context_id) is (
                peer_kind == "matching"
            )
            assert "runtime_pricing" not in response.text
            assert receipt.transport_digest not in response.text
            queued = list(_session_event_queues_ref[session_id]._queue)
            assert all(
                "runtime_pricing" not in event for event in queued if isinstance(event, dict)
            )
            assert server.post.await_count == (1 if peer_kind == "matching" else 0)
            assert harness.stream_headers == (
                [{}]
                if peer_kind in {"old-worker", "unrequested"}
                else [{"x-omnigent-runtime-pricing": challenge}]
            )
        finally:
            await client.delete(f"/v1/sessions/{session_id}")


@pytest.mark.parametrize("first_result", ["accepted", "timeout", "unsupported", "malformed"])
async def test_runtime_negotiation_preserves_legacy_and_retries_the_same_worker(
    first_result: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    session_id = "pricing-session"
    issuer = RuntimeConnectionIssuer()
    calls = []

    async def negotiate(path: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        calls.append(json)
        assert path == f"/v1/sessions/{session_id}/runtime-pricing" and timeout == 3.0
        assert set(json) == {"version", "challenge"}
        issuer_id = issuer.negotiate_pricing(json["challenge"])
        if len(calls) == 1 and first_result == "timeout":
            raise httpx.ReadTimeout("Lost negotiation reply")
        return httpx.Response(
            404 if len(calls) == 1 and first_result == "unsupported" else 200,
            json={
                **json,
                "issuer_id": issuer_id,
                **({"version": True} if len(calls) == 1 and first_result == "malformed" else {}),
            },
            request=httpx.Request("POST", "https://worker.test/runtime-pricing"),
        )

    async with _HarnessHttpClient() as worker:
        worker.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex,
            2**32,
            LaunchPricingIdentity(harness="claude-sdk", provider_name="original"),
            transport=PricingTransport("claude-sdk", "https://provider.example", "private-helper"),
            requires_runtime_receipt=True,
        )
        monkeypatch.setattr(worker, "post", AsyncMock(side_effect=negotiate))
        assert await pricing.worker_headers_for(session_id, worker) == {}
        assert calls == []
        pricing.bind_admission(session_id, uuid4().hex)
        assert await pricing.context_for(session_id, worker) is None
        first_headers = await pricing.worker_headers_for(session_id, worker)
        assert bool(first_headers) is (first_result == "accepted")
        headers = await pricing.worker_headers_for(session_id, worker)
        assert headers == {"x-omnigent-runtime-pricing": calls[0]["challenge"]}
        assert await pricing.worker_headers_for(session_id, worker) == headers
        assert len(calls) == (1 if first_result == "accepted" else 2)
        assert all(call == calls[0] for call in calls)
        pricing.bind_admission(session_id, None)
        assert await pricing.worker_headers_for(session_id, worker) == {}
    server.post.assert_not_awaited()


@pytest.mark.parametrize("credential_kind", ["static", "profile"])
async def test_connected_receipts_keep_original_prices_after_a_new_worker_reports_first(
    monkeypatch: pytest.MonkeyPatch,
    credential_kind: str,
) -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    session_id = "pricing-session"
    reports = []
    boundary = 0

    async def acknowledge(path: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        nonlocal boundary
        assert path == f"/v1/sessions/{session_id}/launch-pricing" and timeout == 3.0
        reports.append(json)
        boundary = max(boundary, json["sequence"])
        return httpx.Response(
            200,
            json={"context_id": uuid4().hex, "historical_before": str(boundary)},
            request=httpx.Request("POST", "https://server.test/launch-pricing"),
        )

    server.post.side_effect = acknowledge
    pricing.bind_admission(session_id, uuid4().hex)
    receipts = []
    workers = []
    async with _HarnessHttpClient() as original, _HarnessHttpClient() as replacement:
        for index, worker in enumerate((original, replacement), 1):
            transport = PricingTransport(
                "claude-sdk",
                f"https://provider-{index}.example",
                f"helper-{index}",
                databricks_profile=f"profile-{index}" if credential_kind == "profile" else None,
            )
            worker.launch_pricing_invocation = HarnessInvocation(
                uuid4().hex,
                index * 2**32,
                LaunchPricingIdentity(
                    harness="claude-sdk",
                    provider_name=f"provider-{index}",
                    rates=LaunchPricingRates(
                        input_per_million=index * 7, output_per_million=index * 11
                    ),
                ),
                transport=transport,
                requires_runtime_receipt=True,
            )
            issuer = RuntimeConnectionIssuer()

            async def negotiate(
                path: str, *, json: dict[str, object], timeout: float, selected=issuer
            ) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={**json, "issuer_id": selected.negotiate_pricing(json["challenge"])},
                    request=httpx.Request("POST", "https://worker.test/runtime-pricing"),
                )

            monkeypatch.setattr(worker, "post", AsyncMock(side_effect=negotiate))
            headers = await pricing.worker_headers_for(session_id, worker)
            challenge = headers["x-omnigent-runtime-pricing"]
            connection = issuer.issue(
                harness="claude-sdk", session_key=session_id, pricing_transport=transport
            )
            receipt = issuer.pricing_receipt(connection, challenge)
            assert receipt is not None
            receipts.append(receipt.model_dump(mode="json"))
            workers.append(worker)

        corruptions = [
            {"issuer_id": uuid4().hex},
            {"connection_id": "invalid"},
            {"sequence": True},
            {"sequence": 0},
            {"sequence": 2**32},
            {"version": True},
            {"transport_digest": "00" * 32},
        ]
        original_invocation = original.launch_pricing_invocation
        assert original_invocation is not None and original_invocation.transport is not None
        original_challenge = hashlib.sha256(original_invocation.id.encode()).hexdigest()
        corruptions.append(
            {
                "transport_digest": replace(
                    original_invocation.transport, databricks_profile="other-profile"
                ).fingerprint(original_challenge)
            }
        )
        for corruption in corruptions:
            assert (
                await pricing.context_for_receipt(
                    session_id, original, {**receipts[0], **corruption}
                )
                is None
            )
        assert await pricing.context_for_receipt(session_id, original, receipts[1]) is None
        server.post.assert_not_awaited()

        newer_context = await pricing.context_for_receipt(session_id, replacement, receipts[1])
        original_context = await pricing.context_for_receipt(session_id, original, receipts[0])
        assert newer_context is not None and original_context is not None
        assert newer_context != original_context
        assert (
            await pricing.context_for_receipt(session_id, original, receipts[0])
            == original_context
        )
        assert [report["sequence"] for report in reports] == [2 * 2**32 + 1, 2**32 + 1]
        assert "historical" not in reports[0] and reports[1]["historical"] is True
        assert [report["identity"]["provider_name"] for report in reports] == [
            "provider-2",
            "provider-1",
        ]
        assert reports[1]["identity"]["rates"]["input_per_million"] == 7
        assert reports[0]["identity"]["rates"]["input_per_million"] == 14
        for worker in workers:
            pricing.forget_session(session_id)
            assert await pricing.context_for_receipt(session_id, worker, receipts[0]) is None


@pytest.mark.parametrize("change", ["disabled", "rebound", "forgotten-rebound"])
async def test_late_worker_negotiation_cannot_restore_retired_state(
    change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pricing = RunnerLaunchPricing(AsyncMock(spec_set=httpx.AsyncClient))
    session_id = "pricing-session"
    pricing.bind_admission(session_id, uuid4().hex)
    entered, release = asyncio.Event(), asyncio.Event()

    async def negotiate(_path: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(
            200,
            json={**json, "issuer_id": uuid4().hex},
            request=httpx.Request("POST", "https://worker.test/runtime-pricing"),
        )

    async with _HarnessHttpClient() as worker:
        worker.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex,
            2**32,
            LaunchPricingIdentity(harness="claude-sdk", provider_name="original"),
            transport=PricingTransport("claude-sdk", "https://provider.example", "private-helper"),
            requires_runtime_receipt=True,
        )
        monkeypatch.setattr(worker, "post", AsyncMock(side_effect=negotiate))
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(pricing.worker_headers_for(session_id, worker))
            await entered.wait()
            if change == "forgotten-rebound":
                pricing.forget_session(session_id)
            pricing.bind_admission(session_id, None if change == "disabled" else uuid4().hex)
            release.set()
        assert task.result() == {} and pricing._worker_peers == {}


@pytest.mark.parametrize("worker_ordinal", [2**31 - 1, 2**31])
async def test_runtime_receipt_sequence_never_wraps_database_order(
    worker_ordinal: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": uuid4().hex},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    issuer = RuntimeConnectionIssuer()
    issuer._sequence = 2**32 - 2
    transport = PricingTransport("claude-sdk", "https://provider.example", "private-helper")

    async def negotiate(_path: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        return httpx.Response(
            200,
            json={**json, "issuer_id": issuer.negotiate_pricing(json["challenge"])},
            request=httpx.Request("POST", "https://worker.test/runtime-pricing"),
        )

    async with _HarnessHttpClient() as worker:
        worker.launch_pricing_invocation = HarnessInvocation(
            uuid4().hex,
            worker_ordinal * 2**32,
            LaunchPricingIdentity(harness="claude-sdk", provider_name="original"),
            transport=transport,
            requires_runtime_receipt=True,
        )
        monkeypatch.setattr(worker, "post", AsyncMock(side_effect=negotiate))
        headers = await pricing.worker_headers_for("session", worker)
        challenge = headers["x-omnigent-runtime-pricing"]
        connection = issuer.issue(
            harness="claude-sdk", session_key="session", pricing_transport=transport
        )
        receipt = issuer.pricing_receipt(connection, challenge)
        assert receipt is not None and receipt.sequence == 2**32 - 1
        context = await pricing.context_for_receipt(
            "session", worker, receipt.model_dump(mode="json")
        )
        if worker_ordinal < 2**31:
            assert context is not None
            assert server.post.await_args.kwargs["json"]["sequence"] == 2**63 - 1
        else:
            assert context is None
            server.post.assert_not_awaited()
        overflow = issuer.issue(
            harness="claude-sdk", session_key="session", pricing_transport=transport
        )
        assert issuer.pricing_receipt(overflow, challenge) is None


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


@pytest.fixture
def native_producer():
    identity = LaunchPricingIdentity(
        harness="codex-native",
        provider_name="native-original",
        rates=LaunchPricingRates(input_per_million=7, output_per_million=11),
    )
    owner = NativeCodexPricingOwner(
        NativeCodexPricingCandidate(identity, "native-provider", b"{}"),
        SimpleNamespace(returncode=None),
    )
    capture = owner.begin_resume_usage("owned")
    assert capture is not None
    owner.finish_resume_usage(capture, NativeCodexUsageBaseline(23, 7, 5, 6))
    response = {"result": {"thread": {"id": "owned"}, "modelProvider": "native-provider"}}
    binding = owner.confirm_thread("owned", response)
    assert binding is not None and binding.usage_baseline is not None
    return owner, binding, response


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "reconnect",
        "disable",
        "forget",
        "new-lifetime",
        "new-publisher",
        "foreign-session",
        "exit",
        "retire",
        "process",
        "candidate",
        "server-lost",
    ],
)
async def test_prepared_native_publisher_keeps_one_slot_and_original_lifetime(
    native_producer, change: str
) -> None:
    owner, binding, _ = native_producer
    context_id = uuid4().hex
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": context_id},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    reserve = Mock(return_value=3 * 2**32)
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    reserve.assert_not_called()
    pricing.bind_admission("session", uuid4().hex)
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    reserve.assert_called_once_with("session")
    assert await owner.publish_thread(binding) == context_id
    assert server.post.await_args.kwargs["json"]["sequence"] == 3 * 2**32 + binding.sequence

    if change == "reconnect":
        pricing.bind_admission("session", uuid4().hex)
    elif change == "disable":
        pricing.bind_admission("session", None)
    elif change in {"forget", "new-lifetime", "new-publisher"}:
        pricing.forget_session("session")
        if change == "new-publisher":
            pricing = RunnerLaunchPricing(server)
        if change != "forget":
            pricing.bind_admission("session", uuid4().hex)
    elif change == "foreign-session":
        pricing.bind_admission("foreign", uuid4().hex)
        pricing.prepare_native("foreign", owner, reserve_sequence=reserve)
    elif change == "exit":
        owner.process.returncode = 0
    elif change == "retire":
        owner.retire()
    elif change == "process":
        owner.process = SimpleNamespace(returncode=None)
    elif change == "candidate":
        owner.candidate = replace(owner.candidate)
    elif change == "server-lost":
        pricing._server_client = None
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    assert await owner.publish_thread(binding) == (
        context_id if change in {"none", "reconnect", "foreign-session"} else None
    )
    reserve.assert_called_once_with("session")
    server.post.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "missing-admission",
        "legacy",
        "exit",
        "retire",
        "process",
        "candidate",
        "invalid-slot",
    ],
)
async def test_native_rotation_keeps_each_threads_admission_and_counter_boundary(
    native_producer, change: str
) -> None:
    owner, original, _ = native_producer
    original_context, next_context = uuid4().hex, uuid4().hex
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": original_context},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    reserve = Mock(side_effect=[2**32, 1 if change == "invalid-slot" else 3 * 2**32])
    pricing.bind_admission("session", uuid4().hex)
    owner.bind_primary_thread("owned")
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    assert await owner.publish_thread(original) == original_context
    original_frame = owner.observe_usage(_usage_event("owned", (30, 9, 8), (7, 2, 3)))
    assert original_frame is not None and original_frame.context is not None
    admission = uuid4().hex
    if change != "missing-admission":
        pricing.bind_admission("rotated", admission)
    if change == "legacy":
        frame = owner.observe_usage(_usage_event("new-thread", (1, 0, 1), (1, 0, 1)))
        assert owner.usage_context_for_frame("rotated", "new-thread", frame) == "legacy"
    elif change == "exit":
        owner.process.returncode = 0
    elif change == "retire":
        owner.retire()
    elif change == "process":
        owner.process = SimpleNamespace(returncode=None)
    elif change == "candidate":
        owner.candidate = replace(owner.candidate)
    assert owner.activate_rotated_session("rotated", "new-thread") is (change == "none")
    assert "new-thread" not in owner._baselines
    assert reserve.call_count == (2 if change in {"none", "invalid-slot"} else 1)
    server.post.assert_awaited_once()
    if change != "none":
        return

    assert owner.activate_rotated_session("rotated", "new-thread")
    assert not owner.activate_rotated_session("foreign", "owned")
    assert not owner.activate_rotated_session("session", "new-thread")
    assert reserve.call_count == 2
    capture = owner.begin_resume_usage("new-thread")
    assert capture is not None
    owner.finish_resume_usage(capture, NativeCodexUsageBaseline(0, 0, 0))
    binding = owner.confirm_thread(
        "new-thread",
        {"result": {"thread": {"id": "new-thread"}, "modelProvider": "native-provider"}},
    )
    assert binding is not None
    assert (
        await pricing.context_for_native("session", owner, binding, process_sequence=2**32) is None
    )
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": next_context},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    assert await owner.publish_thread(binding) == next_context
    report = server.post.await_args.kwargs["json"]
    assert server.post.await_args.args == ("/v1/sessions/rotated/launch-pricing",)
    assert report["admission_id"] == admission
    assert report["sequence"] == 3 * 2**32 + binding.sequence
    assert report["baseline"] == NativeCodexUsageBaseline(0, 0, 0).as_report()
    frame = owner.observe_usage(_usage_event("new-thread", (1, 0, 1), (1, 0, 1)))
    assert frame is not None and frame.context is not None
    assert frame.context.session_id == "rotated" and frame.context.context_id == next_context
    pricing.forget_session("session")
    assert original_frame.context.session_id == "session"
    assert original_frame.context.context_id == original_context
    late = owner.observe_usage(_usage_event("owned", (30, 9, 8), (7, 2, 3)))
    assert late is not None and late.context is None
    assert await owner.publish_thread(binding) == next_context
    pricing.forget_session("rotated")
    pricing.bind_admission("rotated", uuid4().hex)
    assert not owner.activate_rotated_session("rotated", "new-thread")
    assert await owner.publish_thread(binding) is None
    assert server.post.await_count == 2 and reserve.call_count == 2


async def test_native_rotation_does_not_reassign_an_original_pending_acknowledgement(
    native_producer,
) -> None:
    owner, original, _ = native_producer
    original_context, next_context = uuid4().hex, uuid4().hex
    entered, release = asyncio.Event(), asyncio.Event()

    async def acknowledge(path, **kwargs):
        if path == "/v1/sessions/session/launch-pricing":
            entered.set()
            await release.wait()
            context_id = original_context
        else:
            assert path == "/v1/sessions/rotated/launch-pricing"
            context_id = next_context
        return httpx.Response(
            200,
            json={"context_id": context_id},
            request=httpx.Request("POST", "https://server.test/launch-pricing"),
        )

    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.side_effect = acknowledge
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    pricing.bind_admission("rotated", uuid4().hex)
    owner.bind_primary_thread("owned")
    pricing.prepare_native("session", owner, reserve_sequence=Mock(return_value=2**32))
    pending = asyncio.create_task(owner.publish_thread(original))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            assert owner.activate_rotated_session("rotated", "new-thread")
            capture = owner.begin_resume_usage("new-thread")
            assert capture is not None
            owner.finish_resume_usage(capture, NativeCodexUsageBaseline(0, 0, 0))
            binding = owner.confirm_thread(
                "new-thread",
                {"result": {"thread": {"id": "new-thread"}, "modelProvider": "native-provider"}},
            )
            assert binding is not None and await owner.publish_thread(binding) == next_context
            release.set()
            assert await pending == original_context
        assert owner._usage_contexts[original.invocation_id].session_id == "session"
        assert owner._usage_contexts[binding.invocation_id].session_id == "rotated"
        assert server.post.await_count == 2
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize(
    "boundary",
    [
        "current",
        "launch-relay",
        "unrelated-callback",
        "wrong-bridge",
        "missing-admission",
        "wrong-client",
        "wrong-socket",
    ],
)
async def test_rotated_native_pricing_hook_resolves_only_its_original_owned_backend(
    native_publisher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from omnigent.harnesses.codex_native.bridge import (
        CodexNativeBridgeState,
        write_bridge_state,
    )
    from omnigent.runner.native import orchestration

    owner, _, pricing, _, _, _, _ = native_publisher
    owner.bind_primary_thread("owned")
    if boundary != "missing-admission":
        pricing.bind_admission("rotated", uuid4().hex)
    bridge_dir = tmp_path / "bridge"
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="rotated",
            thread_id="new-thread",
            socket_path="ws://127.0.0.1:8765",
            codex_home=str(tmp_path / "codex"),
        ),
    )
    observer = SimpleNamespace(
        _pricing_owner=object() if boundary == "wrong-client" else owner,
        publish_initial_pricing=AsyncMock(),
        prepare_initial_pricing=AsyncMock(),
    )
    app_server = SimpleNamespace(
        listen_url="ws://127.0.0.1:9999" if boundary == "wrong-socket" else "ws://127.0.0.1:8765",
        pricing_owner=owner,
        initial_pricing_hook=True,
        initial_pricing_client=observer,
    )
    monkeypatch.setattr(orchestration, "_AUTO_CODEX_APP_SERVERS", {"session": app_server})
    monkeypatch.setattr(
        orchestration,
        "_AUTO_CODEX_BRIDGE_DIRS",
        {"session": tmp_path / "other" if boundary == "wrong-bridge" else bridge_dir},
    )
    callback_session = {"launch-relay": "session", "unrelated-callback": "unrelated"}.get(
        boundary, "rotated"
    )
    await orchestration.publish_codex_initial_pricing(callback_session, bridge_dir)
    assert "new-thread" not in owner._baselines
    if boundary in {"current", "launch-relay"}:
        observer.publish_initial_pricing.assert_awaited_once_with()
        assert owner._publisher_session == "rotated"
        assert owner._primary_thread_id == "new-thread"
        await orchestration.publish_codex_initial_pricing("rotated", bridge_dir)
        assert observer.publish_initial_pricing.await_count == 2
    else:
        observer.publish_initial_pricing.assert_not_awaited()
        assert owner._publisher_session == "session"
    await orchestration.publish_codex_initial_pricing(
        callback_session, bridge_dir, prepare_only=True
    )
    if boundary in {"current", "launch-relay"}:
        observer.prepare_initial_pricing.assert_awaited_once_with()
    else:
        observer.prepare_initial_pricing.assert_not_awaited()
    assert "new-thread" not in owner._baselines


@pytest.mark.parametrize(
    "boundary",
    [
        "current",
        "retired",
        "wrong-bridge",
        "wrong-socket",
        "replaced",
        "client-replaced",
        "missing-admission",
        "process-exited",
        "cancelled",
    ],
)
async def test_native_reset_model_hook_waits_for_the_committed_target_admission(
    native_publisher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.harnesses.codex_native import pricing as native_pricing
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
    from omnigent.runner.native import orchestration

    owner, _, pricing, server, _, usage, _ = native_publisher
    owner.bind_primary_thread("owned")
    bridge_dir = tmp_path / "bridge"
    original = CodexNativeBridgeState(
        session_id="session",
        thread_id="owned",
        socket_path="ws://127.0.0.1:8765",
        codex_home=str(tmp_path / "codex"),
    )
    write_bridge_state(bridge_dir, original)
    observer = SimpleNamespace(
        _pricing_owner=owner,
        publish_initial_pricing=AsyncMock(),
        prepare_initial_pricing=AsyncMock(),
    )
    backend = SimpleNamespace(
        listen_url=original.socket_path,
        pricing_owner=owner,
        initial_pricing_hook=True,
        initial_pricing_client=observer,
    )
    backends = {"session": backend}
    bridges = {"session": bridge_dir}
    monkeypatch.setattr(orchestration, "_AUTO_CODEX_APP_SERVERS", backends)
    monkeypatch.setattr(orchestration, "_AUTO_CODEX_BRIDGE_DIRS", bridges)
    entered, release = asyncio.Event(), asyncio.Event()
    if boundary in {"missing-admission", "process-exited"}:
        monkeypatch.setattr(native_pricing, "_ROTATION_ADMISSION_WAIT_S", 0.05)

    async def create_replacement(**kwargs) -> str:
        entered.set()
        await release.wait()
        if boundary != "missing-admission":
            pricing.bind_admission("rotated", uuid4().hex)
        write_bridge_state(
            bridge_dir,
            replace(
                original,
                session_id="rotated",
                thread_id="new-thread",
                socket_path=(
                    "ws://127.0.0.1:9999" if boundary == "wrong-socket" else original.socket_path
                ),
            ),
        )
        if boundary == "retired":
            owner.retire()
        elif boundary == "wrong-bridge":
            bridges["session"] = tmp_path / "other"
        elif boundary == "replaced":
            backends["session"] = SimpleNamespace(**vars(backend))
        elif boundary == "client-replaced":
            backend.initial_pricing_client = SimpleNamespace(**vars(observer))
        elif boundary == "process-exited":
            owner.process.returncode = 0
        return "rotated"

    monkeypatch.setattr(forwarder, "_create_thread_replacement_session", create_replacement)
    monkeypatch.setattr(forwarder, "post_clear_supersession", AsyncMock())
    target = forwarder._ForwarderTarget(
        session_id="session",
        thread_id="owned",
        delta_coalescer=SimpleNamespace(flush=AsyncMock(), close=AsyncMock()),
        usage_coalescer=usage,
        elicitation_tracker=SimpleNamespace(close=AsyncMock()),
    )
    rotating = asyncio.create_task(
        forwarder._maybe_rotate_session_on_thread_started(
            ap_client=server,
            target=target,
            bridge_dir=bridge_dir,
            app_server_url=original.socket_path,
            event={"method": "thread/started", "params": {"thread": {"id": "new-thread"}}},
        )
    )
    model = None
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            await orchestration.publish_codex_initial_pricing(
                "session", bridge_dir, prepare_only=True
            )
            observer.prepare_initial_pricing.assert_awaited_once_with()
            model = asyncio.create_task(
                orchestration.publish_codex_initial_pricing("session", bridge_dir)
            )
            await asyncio.sleep(0)
            observer.publish_initial_pricing.assert_not_awaited()
            assert not model.done()
            assert owner._publisher_session == "session"
            if boundary == "cancelled":
                model.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await model
            release.set()
            assert await rotating
            if boundary != "cancelled":
                await model
            if boundary == "current":
                observer.publish_initial_pricing.assert_awaited_once_with()
                assert owner._publisher_session == "rotated"
                assert owner._primary_thread_id == "new-thread"
            else:
                observer.publish_initial_pricing.assert_not_awaited()
            assert "new-thread" not in owner._baselines
            server.post.assert_not_awaited()
    finally:
        release.set()
        for task in [rotating, model]:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in [rotating, model] if task is not None), return_exceptions=True
        )


async def test_native_reset_pricing_admission_does_not_wait_for_old_session_cleanup(
    native_publisher, tmp_path: Path
) -> None:
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.harnesses.codex_native.bridge import read_bridge_state

    owner, _, pricing, server, _, _, _ = native_publisher
    owner.bind_primary_thread("owned")
    owner.begin_rotation("new-thread")
    pricing.bind_admission("rotated", uuid4().hex)
    entered, release = asyncio.Event(), asyncio.Event()
    response = httpx.Response(
        200,
        json={"id": "rotated"},
        request=httpx.Request("POST", "https://server.test/v1/sessions"),
    )

    async def patch(path, **kwargs):
        if path == "/v1/sessions/session":
            assert kwargs == {"json": {"runner_id": ""}}
            entered.set()
            await release.wait()
        return response

    api = SimpleNamespace(
        get=AsyncMock(
            return_value=httpx.Response(
                200,
                json={"agent_id": "agent", "runner_id": "runner", "labels": {}},
                request=httpx.Request("GET", "https://server.test/v1/sessions/session"),
            )
        ),
        post=AsyncMock(return_value=response),
        patch=AsyncMock(side_effect=patch),
    )
    creation = asyncio.create_task(
        forwarder._create_thread_replacement_session(
            client=api,
            old_session_id="session",
            bridge_dir=tmp_path,
            app_server_url="ws://127.0.0.1:8765",
            new_thread_id="new-thread",
            pricing_owner=owner,
        )
    )
    try:
        async with asyncio.timeout(1):
            await entered.wait()
            assert not creation.done()
            assert await owner.wait_for_rotation()
            assert owner._publisher_session == "rotated"
            assert owner._primary_thread_id == "new-thread"
            assert read_bridge_state(tmp_path).session_id == "rotated"
            assert "new-thread" not in owner._baselines
            server.post.assert_not_awaited()
            release.set()
            assert await creation == "rotated"
    finally:
        release.set()
        if not creation.done():
            creation.cancel()
        await asyncio.gather(creation, return_exceptions=True)


@pytest.mark.parametrize("sequence", [None, 0, True, 1, 2**32 + 1, 2**63])
async def test_native_preparation_rejects_unavailable_or_invalid_slots(
    native_producer, sequence: object
) -> None:
    owner, binding, _ = native_producer
    server = AsyncMock(spec_set=httpx.AsyncClient)
    reserve = Mock(return_value=sequence)
    pricing = RunnerLaunchPricing(None)
    pricing.bind_admission("session", uuid4().hex)
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    reserve.assert_not_called()
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    pricing.prepare_native("session", owner, reserve_sequence=reserve)
    assert await owner.publish_thread(binding) is None
    reserve.assert_called_once_with("session")
    server.post.assert_not_awaited()
    assert not pricing._native_process_sequences


@pytest.mark.parametrize("cancel", [False, True])
async def test_optional_native_publication_preserves_failures_and_cancellation(
    native_producer, cancel: bool
) -> None:
    owner, binding, _ = native_producer
    publish = AsyncMock(
        side_effect=asyncio.CancelledError() if cancel else RuntimeError("offline")
    )
    owner.prepare_publisher(lambda: publish)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await owner.publish_thread(binding)
    else:
        assert await owner.publish_thread(binding) is None
    publish.assert_awaited_once_with(binding)


@pytest.fixture
def native_publisher(native_producer):
    from omnigent.harnesses.codex_native.forwarder import _SessionUsageCoalescer

    owner, binding, _ = native_producer
    context_id = uuid4().hex
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": context_id},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    pricing.prepare_native(
        "session", owner, reserve_sequence=Mock(return_value=2**32), agent_id="agent"
    )
    posts = _RecordingClient()
    coalescer = _SessionUsageCoalescer(
        posts,
        "session",
        baseline=(23, 7, 5),
        pricing_owner=owner,
    )
    return owner, binding, pricing, server, posts, coalescer, context_id


@pytest.mark.parametrize(
    "boundary",
    [
        "current",
        "legacy-peer",
        "protocol",
        "parent",
        "agent",
        "thread",
        "session",
        "admission",
        "prior-legacy",
        "retired",
        "parent-closed",
        "process",
        "old-admission",
    ],
)
async def test_native_child_admission_keeps_its_own_publisher_and_raw_boundary(
    native_publisher, boundary: str
) -> None:
    from omnigent._wrapper_labels import CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.runner.session_init_protocol import SESSION_INIT_PROTOCOL_VERSION

    owner, original, pricing, server, _, _, original_context = native_publisher
    owner.bind_primary_thread("owned")
    assert await owner.publish_thread(original) == original_context
    child_id, child_thread, admission = "child-session", "native-child", uuid4().hex
    envelope = {
        "protocol_version": SESSION_INIT_PROTOCOL_VERSION,
        "server_version": "0.6.0.dev0",
        "session_id": child_id,
        "agent_id": "agent",
        "launch_pricing_admission_id": admission,
        "snapshot": {
            "created_at": 1,
            "updated_at": 1,
            "parent_session_id": "session",
            "labels": {CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: child_thread},
        },
    }
    body = {"child_session_id": child_id, "session_init": envelope}
    previous_admission = None
    if boundary == "legacy-peer":
        body.pop("session_init")
    elif boundary == "protocol":
        envelope["protocol_version"] = 999
    elif boundary == "parent":
        envelope["snapshot"]["parent_session_id"] = "foreign"
    elif boundary == "agent":
        envelope["agent_id"] = "foreign"
    elif boundary == "thread":
        envelope["snapshot"]["labels"][CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY] = "foreign"
    elif boundary == "session":
        envelope["session_id"] = "foreign"
    elif boundary == "admission":
        envelope["launch_pricing_admission_id"] = "invalid"
    elif boundary == "prior-legacy":
        assert owner.usage_context_for_frame(child_id, child_thread, None) == "legacy"
    elif boundary == "retired":
        owner.retire()
    elif boundary == "parent-closed":
        pricing.forget_session("session")
    elif boundary == "process":
        owner.process = SimpleNamespace(returncode=None)
    elif boundary == "old-admission":
        previous_admission = uuid4().hex
        pricing.bind_admission(child_id, previous_admission)

    class ChildRegistrationClient(_RecordingClient):
        async def post(self, url, *, json):
            await super().post(url, json=json)
            return httpx.Response(
                202,
                json=body
                if json["type"] == "external_codex_subagent_start"
                else {"queued": False},
                request=httpx.Request("POST", "https://server.test" + url),
            )

    posts = ChildRegistrationClient()
    registered = await forwarder._register_child_session(
        posts,
        parent_session_id="session",
        parent_thread_id="owned",
        child_thread_id=child_thread,
        item={"id": "native-spawn"},
        pricing_owner=owner,
    )
    assert registered == child_id
    assert (
        posts.posts[0][1]["data"].get("launch_pricing_protocol") == SESSION_INIT_PROTOCOL_VERSION
    ) is (boundary not in {"retired", "parent-closed", "process"})
    assert owner.admit_child_session("session", child_id, child_thread, body) is (
        boundary == "current"
    )
    assert owner._publisher_session == "session" and owner._primary_thread_id == "owned"
    assert child_thread not in owner._baselines
    server.post.assert_awaited_once()
    if boundary != "current":
        assert child_id not in owner._session_publishers
        assert child_thread not in owner._thread_sessions
        assert pricing._admissions.get(child_id) == previous_admission
        return

    prepared = owner._session_publishers[child_id]
    assert owner.admit_child_session("session", child_id, child_thread, body)
    assert owner._session_publishers[child_id] is prepared
    response = {"result": {"thread": {"id": child_thread}, "modelProvider": "native-provider"}}
    unknown = owner.confirm_thread(child_thread, response)
    assert unknown is not None and unknown.usage_baseline is None
    assert await owner.publish_thread(unknown) is None
    server.post.assert_awaited_once()
    capture = owner.begin_resume_usage(child_thread)
    assert capture is not None
    baseline = NativeCodexUsageBaseline(50, 5, 10, 2)
    owner.finish_resume_usage(capture, baseline)
    child = owner.confirm_thread(child_thread, response)
    assert child is not None and child.usage_baseline == baseline
    child_context = uuid4().hex
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": child_context},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    assert await owner.publish_thread(child) == child_context
    report = server.post.await_args.kwargs["json"]
    assert server.post.await_args.args == (f"/v1/sessions/{child_id}/launch-pricing",)
    assert report["admission_id"] == admission
    assert report["baseline"] == baseline.as_report()
    assert report["identity"]["provider_name"] == "native-original"
    child_event = _usage_event(child_thread, (54, 6, 12), (4, 1, 2))
    child_event["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 3
    frame = owner.observe_usage(child_event)
    assert owner.usage_context_for_frame(child_id, child_thread, frame).context_id == child_context
    state = forwarder._CodexForwarderState(parent_session_id="session", pricing_owner=owner)
    state.note_child_thread(child_thread, child_id)
    state.child_usage_baselines[child_thread] = (50, 5, 10)
    parent_usage = forwarder._SessionUsageCoalescer(posts, "session", pricing_owner=owner)
    tracker = forwarder._CodexElicitationTaskTracker()
    try:
        await forwarder._handle_event(
            posts,
            session_id="session",
            bridge_dir=Path(),
            event=NativeCodexUsageEvent(child_event, frame),
            usage_coalescer=parent_usage,
            elicitation_tracker=tracker,
            expected_thread_id="owned",
            forwarder_state=state,
        )
    finally:
        await tracker.close()
        await state.close_child_streams()
    path, event = posts.posts[-1]
    assert path == f"/v1/sessions/{child_id}/events"
    assert event["type"] == "external_session_usage"
    assert event["data"]["launch_pricing_context_id"] == child_context
    assert event["data"]["cumulative_input_tokens"] == 54
    assert event["data"]["cumulative_cache_read_input_tokens"] == 6
    assert event["data"]["cumulative_output_tokens"] == 12
    assert event["data"]["cumulative_cache_creation_input_tokens"] == 3
    original_event = _usage_event("owned", (30, 9, 8), (7, 2, 3))
    original_event["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 7
    assert owner.observe_usage(original_event).context.context_id == original_context
    assert owner._publisher_session == "session" and owner._primary_thread_id == "owned"
    pricing.forget_session(child_id)
    assert not owner.admit_child_session("session", child_id, child_thread, body)
    assert not pricing.native_reporting_available(child_id)
    assert await owner.publish_thread(child) is None
    assert await owner.publish_thread(original) == original_context
    assert server.post.await_count == 2


@pytest.mark.parametrize("first_write", ["accepted", "rejected", "timeout", "cancelled"])
async def test_native_legacy_choice_survives_failed_writes_and_forwarder_replacement(
    native_publisher, first_write: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import forwarder

    owner, binding, _, server, posts, usage, _ = native_publisher
    frame = _usage_event("owned", (30, 9, 8), (7, 2, 3))
    receipt = owner.observe_usage(frame)
    assert receipt is not None
    usage.record(frame["params"], pricing_frame=receipt)
    if first_write == "cancelled":
        started = asyncio.Event()

        async def cancelled_post(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        posts.post = cancelled_post
        task = asyncio.create_task(usage.flush())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        if first_write != "accepted":
            response = httpx.Response(400, request=httpx.Request("POST", "https://server.test"))
            posts.post = AsyncMock(
                side_effect=(
                    [httpx.ReadTimeout("response lost"), response]
                    if first_write == "timeout"
                    else [response]
                )
            )
            monkeypatch.setattr(forwarder, "_sleep", AsyncMock())
        await usage.flush()
    assert await owner.publish_thread(binding) is None
    server.post.assert_not_awaited()
    replacement_posts = _RecordingClient()
    replacement = forwarder._SessionUsageCoalescer(
        replacement_posts,
        "session",
        baseline=(23, 7, 5),
        pricing_owner=owner,
    )
    replacement.record(frame["params"], pricing_frame=receipt)
    await replacement.flush()
    assert replacement_posts.posts[0][1]["data"]["cumulative_input_tokens"] == 7
    assert "launch_pricing_context_id" not in replacement_posts.posts[0][1]["data"]


async def test_native_acknowledgement_arriving_after_legacy_write_cannot_adopt_its_baseline(
    native_publisher,
) -> None:
    owner, binding, _, server, posts, usage, _ = native_publisher
    entered, release = asyncio.Event(), asyncio.Event()
    response = server.post.return_value

    async def pending(*args, **kwargs):
        entered.set()
        await release.wait()
        return response

    server.post.side_effect = pending
    task = asyncio.create_task(owner.publish_thread(binding))
    await entered.wait()
    try:
        event = _usage_event("owned", (30, 9, 8), (7, 2, 3))
        usage.record(event["params"], pricing_frame=owner.observe_usage(event))
        await usage.flush()
    finally:
        release.set()
    assert await task is None
    assert await owner.publish_thread(binding) is None
    server.post.assert_awaited_once()
    assert "launch_pricing_context_id" not in posts.posts[0][1]["data"]


async def test_native_frames_keep_raw_cache_counters_separate_from_inherited_child_offset(
    native_publisher,
) -> None:
    owner, binding, _, _, posts, usage, context_id = native_publisher
    assert await owner.publish_thread(binding) == context_id
    for writes in (8, 9, 9):
        event = _usage_event("owned", (30, 9, 8), (7, 2, 3))
        event["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = writes
        usage.record(event["params"], pricing_frame=owner.observe_usage(event))
        usage.record(
            {"threadId": "owned", "tokenUsage": {"total": {}, "modelContextWindow": 258400}}
        )
        await usage.flush()
    assert len(posts.posts) == 2
    for (_, post), writes in zip(posts.posts, (8, 9), strict=True):
        data = post["data"]
        assert data["launch_pricing_context_id"] == context_id
        assert data["cumulative_input_tokens"] == 30
        assert data["cumulative_cache_read_input_tokens"] == 9
        assert data["cumulative_output_tokens"] == 8
        assert data["cumulative_cache_creation_input_tokens"] == writes


@pytest.mark.parametrize("change", ["forget", "disable", "exit", "foreign", "json", "mutated"])
async def test_unwitnessed_native_frames_cannot_reprice_an_acknowledged_producer(
    native_publisher, change: str
) -> None:
    import json

    owner, binding, pricing, _, posts, usage, context_id = native_publisher
    assert await owner.publish_thread(binding) == context_id
    if change == "forget":
        pricing.forget_session("session")
        pricing.bind_admission("session", uuid4().hex)
    elif change == "disable":
        pricing.bind_admission("session", None)
    elif change == "exit":
        owner.process.returncode = 0
    event = _usage_event("owned", (30, 9, 8), (7, 2, 3))
    if change == "foreign":
        source = replace(owner)
        receipt = source.observe_usage(event)
    else:
        receipt = owner.observe_usage(event)
    if change == "json":
        assert receipt is not None
        wire = json.loads(json.dumps(NativeCodexUsageEvent(event, receipt)))
        assert wire == event and not hasattr(wire, "pricing_frame")
        receipt = None
    elif change == "mutated":
        event["params"]["tokenUsage"]["total"]["inputTokens"] = 31
    usage.record(event["params"], pricing_frame=receipt)
    await usage.flush()
    assert all("launch_pricing_context_id" not in post["data"] for _, post in posts.posts)
    assert all("cumulative_input_tokens" not in post["data"] for _, post in posts.posts)


async def test_native_flush_keeps_newer_frames_while_a_previous_post_is_pending(
    native_publisher,
) -> None:
    owner, binding, _, _, posts, usage, context_id = native_publisher
    assert await owner.publish_thread(binding) == context_id
    entered, release = asyncio.Event(), asyncio.Event()
    original_post = posts.post

    async def blocked_post(*args, **kwargs):
        response = await original_post(*args, **kwargs)
        if len(posts.posts) == 1:
            entered.set()
            await release.wait()
        return response

    posts.post = blocked_post
    event = _usage_event("owned", (30, 9, 8), (7, 2, 3))
    usage.record(event["params"], pricing_frame=owner.observe_usage(event))
    first = asyncio.create_task(usage.flush())
    await entered.wait()
    event = _usage_event("owned", (32, 9, 9), (2, 0, 1))
    usage.record(event["params"], pricing_frame=owner.observe_usage(event))
    second = asyncio.create_task(usage.flush())
    release.set()
    await asyncio.gather(first, second)
    await usage.flush()
    assert [post["data"]["cumulative_input_tokens"] for _, post in posts.posts] == [30, 32]
    assert all(post["data"]["launch_pricing_context_id"] == context_id for _, post in posts.posts)


@pytest.mark.parametrize("first_result", ["accepted", "timeout", "unsupported", "malformed"])
async def test_native_acknowledgement_retains_original_counters_and_reserved_order(
    native_producer, first_result: str
) -> None:
    owner, binding, response = native_producer
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    context_id, admission_id = uuid4().hex, uuid4().hex
    request = httpx.Request("POST", "https://server.test/launch-pricing")
    accepted = httpx.Response(200, json={"context_id": context_id}, request=request)
    first = {
        "accepted": accepted,
        "timeout": httpx.ReadTimeout("reply lost"),
        "unsupported": httpx.Response(404, request=request),
        "malformed": httpx.Response(200, json={"context_id": "invalid"}, request=request),
    }[first_result]
    server.post.side_effect = [first, accepted]
    assert (
        await pricing.context_for_native("session", owner, binding, process_sequence=2**32) is None
    )
    assert not pricing._native_process_sequences
    server.post.assert_not_awaited()
    pricing.bind_admission("session", admission_id)
    assert await pricing.context_for_native("session", owner, binding, process_sequence=2**32) == (
        context_id if first_result == "accepted" else None
    )
    assert owner.confirm_thread("owned", response) is binding
    assert (
        await pricing.context_for_native("session", owner, binding, process_sequence=2**32)
        == context_id
    )
    assert (
        await pricing.context_for_native("session", owner, binding, process_sequence=2 * 2**32)
        is None
    )
    assert server.post.await_count == (1 if first_result == "accepted" else 2)
    for call in server.post.await_args_list:
        assert call.args == ("/v1/sessions/session/launch-pricing",)
        assert call.kwargs == {
            "json": {
                "admission_id": admission_id,
                "invocation_id": binding.invocation_id,
                "sequence": 2**32 + binding.sequence,
                "identity": binding.identity.model_dump(mode="json"),
                "baseline": {
                    "input_tokens": 23,
                    "cache_read_input_tokens": 7,
                    "output_tokens": 5,
                    "cache_creation_input_tokens": 6,
                },
            },
            "timeout": 3.0,
        }
    owner.retire()
    assert (
        await pricing.context_for_native("session", owner, binding, process_sequence=2**32) is None
    )


async def test_native_receipt_keeps_its_session_and_slot_after_publisher_replacement(
    native_producer,
) -> None:
    owner, binding, _ = native_producer
    server = AsyncMock(spec_set=httpx.AsyncClient)
    context = uuid4().hex
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": context},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("original", uuid4().hex)
    assert (
        await pricing.context_for_native("original", owner, binding, process_sequence=2**32)
        == context
    )
    pricing.forget_session("original")
    replacement = RunnerLaunchPricing(server)
    replacement.bind_admission("another", uuid4().hex)
    replacement.bind_admission("original", uuid4().hex)
    assert (
        await replacement.context_for_native("another", owner, binding, process_sequence=2**32)
        is None
    )
    assert (
        await replacement.context_for_native(
            "original", owner, binding, process_sequence=2 * 2**32
        )
        is None
    )
    server.post.assert_awaited_once()
    assert (
        await replacement.context_for_native("original", owner, binding, process_sequence=2**32)
        == context
    )
    assert server.post.await_count == 2
    assert (
        server.post.await_args_list[0].kwargs["json"]["invocation_id"]
        == (server.post.await_args_list[1].kwargs["json"]["invocation_id"])
    )


@pytest.mark.parametrize("fault", ["copied", "other-owner", "unknown-baseline", "lost-authority"])
async def test_native_publication_requires_the_exact_live_confirmation(
    native_producer, fault: str
) -> None:
    owner, binding, response = native_producer
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    if fault == "copied":
        copied = replace(binding)
        assert copied == binding and copied.invocation_id == binding.invocation_id
        binding = copied
    elif fault == "other-owner":
        owner = NativeCodexPricingOwner(owner.candidate, owner.process)
    elif fault == "unknown-baseline":
        binding = owner.confirm_thread(
            "unknown",
            {"result": {"thread": {"id": "unknown"}, "modelProvider": "native-provider"}},
        )
        assert binding.usage_baseline is None
    else:
        assert (
            owner.confirm_thread(
                "owned", {"result": {"thread": {"id": "owned"}, "modelProvider": "other"}}
            )
            is None
        )
        assert not owner.is_current(binding)
        renewed = owner.confirm_thread("owned", response)
        assert renewed.usage_baseline is None and renewed.invocation_id != binding.invocation_id
        assert (
            await pricing.context_for_native("session", owner, renewed, process_sequence=2**32)
            is None
        )
    assert (
        await pricing.context_for_native("session", owner, binding, process_sequence=2**32) is None
    )
    server.post.assert_not_awaited()
    assert not pricing._accepted and not pricing._native_process_sequences


@pytest.mark.parametrize("sequence", [True, 0, 1, -(2**32), 2**63, float(2**32)])
async def test_native_process_slot_cannot_overlap_connection_bits_or_overflow(
    native_producer, sequence: object
) -> None:
    owner, binding, _ = native_producer
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    assert (
        await pricing.context_for_native(
            "session", owner, binding, process_sequence=cast(int, sequence)
        )
        is None
    )
    server.post.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        "exit",
        "retire",
        "process",
        "candidate",
        "authority",
        "disabled",
        "rebound",
        "forgotten",
        "forgotten-rebound",
    ],
)
async def test_native_late_and_queued_acknowledgements_cannot_restore_old_ownership(
    native_producer, change: str
) -> None:
    owner, binding, _ = native_producer
    server = AsyncMock(spec_set=httpx.AsyncClient)
    pricing = RunnerLaunchPricing(server)
    first_admission, next_admission = uuid4().hex, uuid4().hex
    first_context, next_context = uuid4().hex, uuid4().hex
    entered, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reports = []

    async def acknowledge(path: str, *, json: dict, timeout: float) -> httpx.Response:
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
            request=httpx.Request("POST", "https://server.test/launch-pricing"),
        )

    class ObservedLock(asyncio.Lock):
        async def __aenter__(self) -> None:
            if self.locked():
                queued.set()
            await super().__aenter__()

    server.post.side_effect = acknowledge
    pricing.bind_admission("session", first_admission)
    pricing._locks[("session", binding.invocation_id)] = ObservedLock()
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(
            pricing.context_for_native("session", owner, binding, process_sequence=2**32)
        )
        await entered.wait()
        waiting = tasks.create_task(
            pricing.context_for_native("session", owner, binding, process_sequence=2**32)
        )
        await queued.wait()
        if change == "exit":
            owner.process.returncode = 0
        elif change == "retire":
            owner.retire()
        elif change == "process":
            owner.process = SimpleNamespace(returncode=None)
        elif change == "candidate":
            owner.candidate = replace(owner.candidate)
        elif change == "authority":
            owner.confirm_thread(
                "owned", {"result": {"thread": {"id": "owned"}, "modelProvider": "other"}}
            )
        elif change.startswith("forgotten"):
            pricing.forget_session("session")
        if change.endswith("rebound"):
            pricing.bind_admission("session", next_admission)
        elif change == "disabled":
            pricing.bind_admission("session", None)
        release.set()
    assert pending.result() is None
    assert waiting.result() == (next_context if change == "rebound" else None)
    assert first_context not in pricing._accepted.values()
    if change.startswith("forgotten"):
        assert not pricing._native_process_sequences
    if change == "forgotten-rebound":
        assert len(reports) == 1
        assert (
            await pricing.context_for_native("session", owner, binding, process_sequence=2**32)
            == next_context
        )
    assert len(reports) == (2 if change in {"rebound", "forgotten-rebound"} else 1)


async def test_native_confirmation_order_reaches_the_bound_without_wrapping(
    native_producer,
) -> None:
    owner, _, _ = native_producer
    owner._confirmation_sequence = 2**32 - 2
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": uuid4().hex},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    process_sequence = (2**31 - 1) * 2**32
    for thread_id in ("last", "exhausted"):
        owner.note_fresh_thread(thread_id)
        binding = owner.confirm_thread(
            thread_id,
            {"result": {"thread": {"id": thread_id}, "modelProvider": "native-provider"}},
        )
        context = await pricing.context_for_native(
            "session", owner, binding, process_sequence=process_sequence
        )
        assert (context is not None) is (thread_id == "last")
    server.post.assert_awaited_once()
    assert server.post.await_args.kwargs["json"]["sequence"] == 2**63 - 1
