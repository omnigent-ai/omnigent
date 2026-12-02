"""Native pricing starts at the real provider decision and owned startup client."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.asyncio.client import ClientConnection

from omnigent.harnesses.codex_native import app_server as native
from omnigent.harnesses.codex_native import forwarder
from omnigent.harnesses.codex_native.pricing import (
    NativeCodexPricingCandidate,
    NativeCodexUsageBaseline,
)
from omnigent.onboarding.provider_config import FamilyConfig, ModelPricingConfig, ProviderEntry
from tests.harnesses.codex_native.forwarder._support import _RecordingClient, _usage_event
from tests.harnesses.codex_native.session.test_subscription import _FakeCodexWebSocket


@pytest.fixture
def selected_launch():
    provider = ProviderEntry(
        name="selected-provider",
        kind="key",
        families={
            "openai": FamilyConfig(
                base_url="https://model.example.test/v1",
                api_key="fixture-private-key",
                pricing=ModelPricingConfig(input_per_million=7, output_per_million=11),
            )
        },
    )
    launch = native._codex_provider_launch(provider, "fixture-model")
    assert launch is not None and launch.pricing_candidate is not None
    return provider, launch, tomllib.loads("\n".join(launch.config_overrides))


def test_native_candidate_retains_selected_rates_and_transport(selected_launch) -> None:
    provider, launch, config = selected_launch
    candidate = launch.pricing_candidate
    identity = candidate.matching_config(config)
    assert identity is not None and identity.provider_name == "selected-provider"
    assert identity.harness == "codex-native" and identity.rates is not None
    assert identity.rates.input_per_million == 7
    provider.families["openai"] = replace(
        provider.families["openai"],
        pricing=ModelPricingConfig(input_per_million=70, output_per_million=110),
    )
    launch.config_overrides.clear()
    config["model"] = "another-fixture-model"
    assert candidate.matching_config(config) == identity
    assert identity.rates.output_per_million == 11
    assert "fixture-private-key" not in repr(candidate)
    assert "selected-provider" not in repr(candidate)
    assert "pricing" not in config


@pytest.mark.parametrize(
    ("path", "replacement"),
    [
        (("model_provider",), "managed-provider"),
        (("model_providers",), None),
        (("model_providers", "omnigent_provider"), None),
        (("model_providers", "omnigent_provider", "base_url"), "https://other.example.test/v1"),
        (("model_providers", "omnigent_provider", "auth"), None),
        (("model_providers", "omnigent_provider", "auth", "args"), ["-c", "printf %s changed"]),
        (("model_providers", "omnigent_provider", "env_key"), "ANOTHER_CREDENTIAL"),
        (("model_providers", "omnigent_provider", "http_headers"), {"Authorization": "other"}),
        (("model_providers", "omnigent_provider", "wire_api"), "chat"),
        (("model_providers", "omnigent_provider", "unexpected"), float("nan")),
    ],
)
def test_native_candidate_rejects_other_or_unreadable_authority(
    selected_launch, path: tuple[str, ...], replacement: object
) -> None:
    _, launch, config = selected_launch
    changed = copy.deepcopy(config)
    target = changed
    for segment in path[:-1]:
        target = target[segment]
    target[path[-1]] = replacement
    assert launch.pricing_candidate.matching_config(changed) is None
    assert launch.pricing_candidate.matching_config(config) is not None


@pytest.mark.parametrize("command", ["profile-auth auth-token", "printf %s", "printf %s ''"])
def test_native_dynamic_or_empty_helper_is_not_a_pricing_candidate(
    selected_launch, command: str
) -> None:
    provider, _, _ = selected_launch
    provider.families["openai"] = replace(
        provider.families["openai"], api_key=None, auth_command=command
    )
    launch = native._codex_provider_launch(provider, "fixture-model")
    assert launch is not None and launch.pricing_candidate is None
    assert command in str(tomllib.loads("\n".join(launch.config_overrides)))


@pytest.mark.parametrize("overrides", [["model_provider='unknown'"], ["malformed override"]])
def test_native_unavailable_transport_metadata_keeps_the_launch_usable(
    selected_launch, overrides: list[str]
) -> None:
    provider, _, _ = selected_launch
    assert NativeCodexPricingCandidate.capture(provider, overrides) is None


@pytest.mark.parametrize("rate", [float("inf"), float("nan")])
def test_native_invalid_pricing_metadata_does_not_refuse_the_model_launch(
    selected_launch, rate: float
) -> None:
    provider, _, _ = selected_launch
    provider.families["openai"] = replace(
        provider.families["openai"],
        pricing=ModelPricingConfig(input_per_million=rate, output_per_million=11),
    )
    launch = native._codex_provider_launch(provider, "fixture-model")
    assert launch is not None and launch.pricing_candidate is None
    assert launch.model == "fixture-model" and launch.config_overrides


async def test_native_older_client_keeps_the_candidate_unconfirmed(
    selected_launch, tmp_path: Path
) -> None:
    _, launch, _ = selected_launch
    server = native.CodexNativeAppServer(
        codex_path=sys.executable,
        socket_path=tmp_path / "app.sock",
        codex_home=tmp_path / "home",
        cwd=tmp_path,
        bridge_dir=tmp_path / "bridge",
        env={},
        config_overrides=launch.config_overrides,
        pricing_candidate=launch.pricing_candidate,
    )
    server.codex_cli_version = (0, 165, 0)
    server.connected_pricing_candidate = launch.pricing_candidate.identity
    client = SimpleNamespace(request=AsyncMock())
    await server._pin_effective_model_provider(client)
    assert server.connected_pricing_candidate is None
    client.request.assert_not_awaited()


@pytest.fixture
def owned_server(selected_launch, tmp_path: Path):
    _, launch, _ = selected_launch
    server = native.CodexNativeAppServer(
        codex_path=sys.executable,
        socket_path=tmp_path / "app.sock",
        codex_home=tmp_path / "home",
        cwd=tmp_path,
        bridge_dir=tmp_path / "bridge",
        env={},
        config_overrides=launch.config_overrides,
        pricing_candidate=launch.pricing_candidate,
    )
    server.codex_cli_version = (0, 166, 0)
    server.proc = Mock(spec=asyncio.subprocess.Process, returncode=None)
    return server


@pytest.mark.parametrize(
    "result",
    [
        {"thread": {"id": "owned"}, "modelProvider": "omnigent_provider"},
        {"thread": {"id": "owned", "modelProvider": "omnigent_provider"}},
        {
            "thread": {"id": "owned", "modelProvider": "omnigent_provider"},
            "modelProvider": "omnigent_provider",
        },
    ],
)
async def test_owned_subscription_confirms_only_the_actual_thread_and_frozen_rates(
    owned_server, selected_launch, result: dict
) -> None:
    provider, launch, config = selected_launch
    client = SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    await owned_server._pin_effective_model_provider(client)
    owner = owned_server.pricing_owner
    assert owner is not None
    provider.families.clear()
    owned_server.pricing_candidate = None
    confirmed = owner.confirm_thread("owned", {"result": result})
    assert confirmed is not None and confirmed.thread_id == "owned"
    assert confirmed.identity is launch.pricing_candidate.identity
    assert confirmed.identity.rates.input_per_million == 7
    assert "fixture-private-key" not in repr(confirmed)
    assert "selected-provider" not in repr(owner)
    assert owner.confirm_thread("another-thread", {"result": result}) is None
    client.request.assert_awaited_once()


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"result": None},
        {"result": {"thread": None, "modelProvider": "omnigent_provider"}},
        {"result": {"thread": {"id": "owned"}}},
        {"result": {"thread": {"id": "other"}, "modelProvider": "omnigent_provider"}},
        {"result": {"thread": {"id": "owned"}, "modelProvider": None}},
        {"result": {"thread": {"id": "owned"}, "modelProvider": "changed"}},
        {
            "result": {
                "thread": {"id": "owned", "modelProvider": "changed"},
                "modelProvider": "omnigent_provider",
            }
        },
        {
            "error": {"code": -1},
            "result": {"thread": {"id": "owned"}, "modelProvider": "omnigent_provider"},
        },
    ],
)
async def test_unknown_or_conflicting_thread_authority_is_not_confirmed(
    owned_server, selected_launch, response: dict
) -> None:
    _, _, config = selected_launch
    await owned_server._pin_effective_model_provider(
        SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    )
    assert owned_server.pricing_owner.confirm_thread("owned", response) is None


@pytest.mark.parametrize("retirement", ["exit", "close", "refresh"])
async def test_prior_owner_cannot_confirm_after_process_exit_or_retirement(
    owned_server, selected_launch, retirement: str
) -> None:
    _, _, config = selected_launch
    client = SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    await owned_server._pin_effective_model_provider(client)
    owner = owned_server.pricing_owner
    response = {"result": {"thread": {"id": "owned"}, "modelProvider": "omnigent_provider"}}
    confirmed = owner.confirm_thread("owned", response)
    assert confirmed is not None
    if retirement == "exit":
        owned_server.proc.returncode = 1
    elif retirement == "close":
        owned_server.proc.returncode = 0
        await owned_server.close()
        assert owned_server.pricing_owner is None
    else:
        await owned_server._pin_effective_model_provider(client)
        assert owned_server.pricing_owner is not owner
        assert owned_server.pricing_owner.confirm_thread("owned", response) == confirmed
    assert owner.confirm_thread("owned", response) is None
    assert confirmed.identity.rates.input_per_million == 7


@pytest.mark.parametrize("replacement", ["close", "process", "candidate", "new-probe"])
async def test_late_startup_read_cannot_publish_for_a_replaced_owner(
    owned_server, selected_launch, replacement: str
) -> None:
    _, _, config = selected_launch
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_read(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"result": {"config": config}}

    pending = asyncio.create_task(
        owned_server._pin_effective_model_provider(SimpleNamespace(request=delayed_read))
    )
    try:
        await entered.wait()
        if replacement == "close":
            owned_server.proc.returncode = 0
            await owned_server.close()
        elif replacement == "process":
            owned_server.proc = Mock(spec=asyncio.subprocess.Process, returncode=None)
        elif replacement == "candidate":
            owned_server.pricing_candidate = None
        else:
            new_config = copy.deepcopy(config)
            new_config["model_provider"] = "managed-provider"
            await owned_server._pin_effective_model_provider(
                SimpleNamespace(request=AsyncMock(return_value={"result": {"config": new_config}}))
            )
        release.set()
        await pending
        assert owned_server.pricing_owner is None
        assert owned_server.connected_pricing_candidate is None
        if replacement == "new-probe":
            assert 'model_provider="managed-provider"' in owned_server.config_overrides
    finally:
        release.set()
        await pending


@pytest.mark.parametrize("matched", [True, False])
async def test_existing_forwarder_subscription_retains_confirmation_without_changing_usage(
    owned_server, selected_launch, tmp_path: Path, matched: bool
) -> None:
    _, _, config = selected_launch
    await owned_server._pin_effective_model_provider(
        SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    )
    client = _RecordingClient()
    usage = forwarder._SessionUsageCoalescer(
        client, "session", pricing_owner=owned_server.pricing_owner
    )
    tracker = forwarder._CodexElicitationTaskTracker()
    response = {
        "result": {
            "thread": {"id": "owned"},
            "modelProvider": "omnigent_provider" if matched else "changed",
        }
    }
    try:
        await forwarder._finish_subscription(
            client,
            response,
            codex_client=SimpleNamespace(request=AsyncMock()),
            session_id="session",
            bridge_dir=tmp_path,
            thread_id="owned",
            usage_coalescer=usage,
            elicitation_tracker=tracker,
            forwarder_state=None,
            received_live_items=False,
            replay_from_turn_id=None,
            replay_history=False,
        )
        assert (usage.native_thread_pricing is not None) is matched
        usage.record({"tokenUsage": {"total": {"inputTokens": 17, "outputTokens": 3}}})
        await usage.flush()
        assert client.posts == [
            (
                "/v1/sessions/session/events",
                {
                    "type": "external_session_usage",
                    "data": {
                        "cumulative_input_tokens": 17,
                        "cumulative_output_tokens": 3,
                        "context_tokens": 17,
                    },
                },
            )
        ]
        usage.confirm_thread_pricing("other", response)
        assert usage.native_thread_pricing is None
    finally:
        await tracker.close()


@pytest.fixture
def materialized_config(selected_launch, owned_server):
    _, _, config = selected_launch
    config = copy.deepcopy(config)
    definition = config["model_providers"]["omnigent_provider"]
    definition.update(
        model_catalog_url=None,
        requires_openai_auth=False,
        supports_websockets=False,
        supports_standalone_web_search=False,
        request_max_retries=7,
        stream_max_retries=7,
        stream_idle_timeout_ms=120000,
    )
    definition["auth"]["cwd"] = str(owned_server.cwd.resolve())
    return config


async def test_native_materialized_defaults_match_the_original_source(
    owned_server, materialized_config
) -> None:
    await owned_server._pin_effective_model_provider(
        SimpleNamespace(
            request=AsyncMock(return_value={"result": {"config": materialized_config}})
        )
    )
    assert owned_server.pricing_owner is not None
    assert owned_server.connected_pricing_candidate.rates.input_per_million == 7
    original = owned_server.pricing_candidate
    assert original.matching_config(materialized_config) is None
    assert (
        original.matching_config(materialized_config, launch_cwd=owned_server.cwd)
        is owned_server.connected_pricing_candidate
    )


@pytest.mark.parametrize(
    ("path", "replacement"),
    [
        (("auth", "cwd"), "/another-config"),
        (("auth", "args"), ["-c", "printf %s another-key"]),
        (("base_url",), "https://other.example.test/v1"),
        (("http_headers",), {"Authorization": "different"}),
        (("wire_api",), "other"),
        (("requires_openai_auth",), True),
        (("supports_websockets",), True),
        (("supports_standalone_web_search",), True),
        (("request_max_retries",), 6),
        (("stream_idle_timeout_ms",), 1000),
        (("unexpected_option",), "unknown"),
    ],
)
async def test_native_normalization_preserves_other_authority_checks(
    owned_server, materialized_config, path: tuple[str, ...], replacement: object
) -> None:
    value = materialized_config["model_providers"]["omnigent_provider"]
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = replacement
    await owned_server._pin_effective_model_provider(
        SimpleNamespace(
            request=AsyncMock(return_value={"result": {"config": materialized_config}})
        )
    )
    assert owned_server.pricing_owner is None


@pytest.mark.parametrize("managed", [False, True])
async def test_native_startup_checks_the_owned_client_without_an_extra_probe(
    selected_launch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    _, launch, config = selected_launch
    monkeypatch.setattr(native, "_clean_codex_env", lambda: {"UNCHANGED": "fixture"})
    monkeypatch.setattr(native, "_configured_app_server_command", tuple)
    server = native.build_codex_native_server(
        socket_path=tmp_path / "app.sock",
        codex_home=tmp_path / "home",
        cwd=tmp_path,
        model=launch.model,
        profile=launch.profile,
        bridge_dir=tmp_path / "bridge",
        codex_path=sys.executable,
        extra_config_overrides=launch.config_overrides,
        pricing_candidate=launch.pricing_candidate,
    )
    server.codex_cli_version = (0, 166, 0)
    config["model_provider"] = "managed-provider" if managed else "omnigent_provider"
    client = SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    await server._pin_effective_model_provider(client)
    assert client.request.await_count == 1
    assert server.env == {"UNCHANGED": "fixture"}
    assert (server.connected_pricing_candidate is None) is managed
    assert f'model_provider="{config["model_provider"]}"' in server.config_overrides
    assert server.pricing_candidate is launch.pricing_candidate
    # The same object may be started again after a disconnect; stale evidence cannot survive.
    client.request.return_value = {"result": {"config": {}}}
    await server._pin_effective_model_provider(client)
    assert server.connected_pricing_candidate is None


@pytest.fixture
async def resumed_owner(owned_server, selected_launch):
    _, _, config = selected_launch
    await owned_server._pin_effective_model_provider(
        SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    )
    assert owned_server.pricing_owner is not None
    return owned_server.pricing_owner


@pytest.fixture
async def native_connection():
    websocket = _FakeCodexWebSocket()
    client = native.CodexAppServerClient(ws_url="ws://127.0.0.1:12345")
    client._ws = cast(ClientConnection, websocket)
    client._reader_task = asyncio.create_task(client._reader_loop())
    try:
        yield client, websocket
    finally:
        await client.close()


async def _send_resume_reply(websocket, raw: str, result: dict, events: list[dict]) -> None:
    websocket.sent.append(raw)
    request = json.loads(raw)
    await websocket.responses.put(json.dumps({"id": request["id"], "result": result}))
    for event in events:
        await websocket.responses.put(json.dumps(event))


@pytest.mark.parametrize(
    "total",
    [
        None,
        [],
        {"inputTokens": 1, "outputTokens": 1},
        {"inputTokens": True, "cachedInputTokens": 0, "outputTokens": 1},
        {"inputTokens": -1, "cachedInputTokens": 0, "outputTokens": 1},
        {"inputTokens": 1.5, "cachedInputTokens": 0, "outputTokens": 1},
        {"inputTokens": 1, "cachedInputTokens": 2, "outputTokens": 1},
        {"inputTokens": 1, "cachedInputTokens": 0, "outputTokens": "1"},
        {
            "inputTokens": 1,
            "cachedInputTokens": 0,
            "outputTokens": 1,
            "cacheWriteInputTokens": True,
        },
        {"inputTokens": 1, "cachedInputTokens": 0, "outputTokens": 1, "cacheWriteInputTokens": -1},
    ],
)
def test_native_usage_seed_requires_complete_nonnegative_integer_counters(total: object) -> None:
    assert NativeCodexUsageBaseline.from_usage(total) is None


async def test_resume_seed_survives_replay_without_consuming_or_tagging_usage(
    resumed_owner, native_connection
) -> None:
    client, websocket = native_connection
    publisher = AsyncMock(return_value="retained-context")
    resumed_owner.prepare_publisher(lambda: publisher)
    initial = _usage_event("owned", (23, 7, 5), (1, 0, 1))
    initial["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 6
    batches = [
        [
            _usage_event("other", (99, 9, 9), (1, 0, 1)),
            initial,
        ],
        [_usage_event("owned", (30, 9, 8), (7, 2, 3))],
    ]
    result = {
        "thread": {"id": "owned", "status": {"type": "idle"}},
        "modelProvider": "omnigent_provider",
    }

    async def reply(raw: str) -> None:
        await _send_resume_reply(websocket, raw, result, batches.pop(0))

    websocket.send = reply
    failed_observer = Mock(side_effect=ValueError("observer failed"))
    with client.observe_events(failed_observer):
        response = await native._resume_codex_thread_with_pricing(
            client, "owned", {"threadId": "owned", "excludeTurns": True}, resumed_owner
        )
    first = resumed_owner.confirm_thread("owned", response)
    publisher.assert_awaited_once_with(first)
    assert publisher.await_args.args[0].usage_baseline is not None
    assert first.usage_baseline.as_report() == {
        "input_tokens": 23,
        "cache_read_input_tokens": 7,
        "output_tokens": 5,
        "cache_creation_input_tokens": 6,
    }
    response = await native._resume_codex_thread_with_pricing(
        client, "owned", {"threadId": "owned", "excludeTurns": True}, resumed_owner
    )
    assert resumed_owner.confirm_thread("owned", response) == first
    assert publisher.await_count == 2
    assert all(call.args[0] is first for call in publisher.await_args_list)
    assert failed_observer.call_count == 1
    assert not client._event_observers
    assert [client._events.get_nowait()["params"]["threadId"] for _ in range(3)] == [
        "other",
        "owned",
        "owned",
    ]
    assert [json.loads(raw)["method"] for raw in websocket.sent] == [
        "thread/resume",
        "thread/resume",
    ]
    posts = _RecordingClient()
    usage = forwarder._SessionUsageCoalescer(posts, "session", pricing_owner=resumed_owner)
    usage.confirm_thread_pricing("owned", response)
    assert usage.native_thread_pricing == first
    usage.record(_usage_event("owned", (30, 9, 8), (7, 2, 3))["params"])
    await usage.flush()
    assert posts.posts[0][1]["data"]["cumulative_input_tokens"] == 30
    assert "launch_pricing_context_id" not in posts.posts[0][1]["data"]


async def test_owned_wire_frame_retains_its_original_context_after_process_retirement(
    resumed_owner, native_connection, tmp_path: Path
) -> None:
    from uuid import uuid4

    import httpx

    from omnigent.harnesses.codex_native.pricing import NativeCodexUsageEvent
    from omnigent.runner.launch_pricing import RunnerLaunchPricing

    client, websocket = native_connection
    before_connect = native.client_for_transport(
        "ws://127.0.0.1:12345", pricing_owner=resumed_owner
    )
    before_connect.bind_pricing_owner(resumed_owner)
    with pytest.raises(ValueError, match="cannot be replaced"):
        before_connect.bind_pricing_owner(replace(resumed_owner))
    with pytest.raises(RuntimeError, match="before connecting"):
        client.bind_pricing_owner(resumed_owner)
    client._pricing_owner = resumed_owner
    context_id = uuid4().hex
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": context_id},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    pricing.bind_admission("session", uuid4().hex)
    pricing.prepare_native("session", resumed_owner, reserve_sequence=Mock(return_value=2**32))
    result = {
        "thread": {"id": "owned", "status": {"type": "idle"}},
        "modelProvider": "omnigent_provider",
    }
    seed = _usage_event("owned", (23, 7, 5), (1, 0, 1))
    seed["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 6

    async def reply(raw: str) -> None:
        await _send_resume_reply(websocket, raw, result, [seed])

    websocket.send = reply
    response = await native._resume_codex_thread_with_pricing(
        client,
        "owned",
        {"threadId": "owned", "excludeTurns": True},
        resumed_owner,
    )
    binding = resumed_owner.confirm_thread("owned", response)
    assert binding is not None
    stream = client.iter_events()
    seeded = await anext(stream)
    assert isinstance(seeded, NativeCodexUsageEvent)
    paid = _usage_event("owned", (30, 9, 8), (7, 2, 3))
    paid["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 8
    await websocket.responses.put(json.dumps(paid))
    async with asyncio.timeout(2):
        observed = await anext(stream)
    assert isinstance(observed, NativeCodexUsageEvent)
    assert json.loads(json.dumps(observed)) == paid
    assert "fixture-private-key" not in repr(observed)
    assert observed.pricing_frame.context is not None
    resumed_owner.retire()
    assert await resumed_owner.publish_thread(binding) is None
    posts = _RecordingClient()
    usage = forwarder._SessionUsageCoalescer(
        posts,
        "session",
        baseline=(23, 7, 5),
        pricing_owner=resumed_owner,
    )
    tracker = forwarder._CodexElicitationTaskTracker()
    try:
        await forwarder._handle_event(
            posts,
            session_id="session",
            bridge_dir=tmp_path,
            event=observed,
            usage_coalescer=usage,
            elicitation_tracker=tracker,
            expected_thread_id="owned",
        )
    finally:
        await tracker.close()
        await stream.aclose()
    data = posts.posts[0][1]["data"]
    assert data["launch_pricing_context_id"] == context_id
    assert data["cumulative_input_tokens"] == 30
    assert data["cumulative_cache_read_input_tokens"] == 9
    assert data["cumulative_output_tokens"] == 8
    assert data["cumulative_cache_creation_input_tokens"] == 8
    assert resumed_owner.observe_usage(paid) is None


@pytest.mark.parametrize(
    "fault",
    [
        "malformed",
        "active-before",
        "active-after",
        "missing-status",
        "active-status",
        "provider",
        "thread",
        "missing-seed",
    ],
)
async def test_unproven_resume_seed_stays_unknown_after_a_later_fresh_claim(
    resumed_owner, native_connection, fault: str
) -> None:
    client, websocket = native_connection
    publisher = AsyncMock()
    resumed_owner.prepare_publisher(lambda: publisher)
    result = {
        "thread": {"id": "owned", "status": {"type": "idle"}},
        "modelProvider": "omnigent_provider",
    }
    seed = _usage_event("owned", (23, 7, 5), (1, 0, 1))
    events = [seed]
    active = {"method": "turn/started", "params": {"threadId": "owned"}}
    if fault == "malformed":
        invalid = copy.deepcopy(seed)
        invalid["params"]["tokenUsage"]["total"]["inputTokens"] = True
        events.insert(0, invalid)
    elif fault == "active-before":
        events.insert(0, active)
    elif fault == "active-after":
        events.append(active)
    elif fault == "missing-status":
        result["thread"].pop("status")
    elif fault == "active-status":
        result["thread"]["status"] = {"type": "active", "activeFlags": []}
    elif fault == "provider":
        result["modelProvider"] = "other"
    elif fault == "thread":
        result["thread"]["id"] = "other"
    elif fault == "missing-seed":
        events.clear()

    async def reply(raw: str) -> None:
        await _send_resume_reply(websocket, raw, result, events)

    websocket.send = reply
    await native._resume_codex_thread_with_pricing(
        client, "owned", {"threadId": "owned", "excludeTurns": True}, resumed_owner
    )
    assert "owned" in resumed_owner._baselines and resumed_owner._baselines["owned"] is None
    resumed_owner.note_fresh_thread("owned")
    assert resumed_owner._baselines["owned"] is None
    assert resumed_owner.begin_resume_usage("owned") is None
    assert not client._event_observers
    publisher.assert_not_awaited()


@pytest.mark.parametrize("change", ["exit", "retire", "process", "candidate"])
async def test_late_resume_seed_cannot_become_a_replacement_producers_baseline(
    resumed_owner, native_connection, change: str
) -> None:
    client, websocket = native_connection
    result = {
        "thread": {"id": "owned", "status": {"type": "idle"}},
        "modelProvider": "omnigent_provider",
    }

    async def reply(raw: str) -> None:
        if change == "exit":
            resumed_owner.process.returncode = 0
        elif change == "retire":
            resumed_owner.retire()
        elif change == "process":
            resumed_owner.process = Mock(spec=asyncio.subprocess.Process, returncode=None)
        else:
            resumed_owner.candidate = replace(resumed_owner.candidate)
        await _send_resume_reply(
            websocket, raw, result, [_usage_event("owned", (23, 7, 5), (1, 0, 1))]
        )

    websocket.send = reply
    await native._resume_codex_thread_with_pricing(
        client, "owned", {"threadId": "owned", "excludeTurns": True}, resumed_owner
    )
    assert not resumed_owner._baselines
    assert not client._event_observers


async def test_cancelled_resume_cleans_observer_and_does_not_seed_the_next_attempt(
    resumed_owner, native_connection
) -> None:
    client, websocket = native_connection
    requested = asyncio.Event()

    async def blocked_reply(raw: str) -> None:
        requested.set()
        await asyncio.Event().wait()

    websocket.send = blocked_reply
    task = asyncio.create_task(
        native._resume_codex_thread_with_pricing(
            client, "owned", {"threadId": "owned", "excludeTurns": True}, resumed_owner
        )
    )
    await requested.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._event_observers and not client._pending_requests
    assert resumed_owner.begin_resume_usage("owned") is not None


async def test_only_a_controlled_new_thread_can_start_with_zero_usage(resumed_owner) -> None:
    response = {"result": {"thread": {"id": "fresh"}, "modelProvider": "omnigent_provider"}}
    assert resumed_owner.confirm_thread("fresh", response).usage_baseline is None
    resumed_owner.note_fresh_thread("fresh")
    confirmed = resumed_owner.confirm_thread("fresh", response)
    assert confirmed.usage_baseline == NativeCodexUsageBaseline(0, 0, 0)
    assert resumed_owner.begin_resume_usage("fresh") is None
