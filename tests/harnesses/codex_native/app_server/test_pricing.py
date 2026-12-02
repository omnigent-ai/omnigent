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


def _complete_initial_zero() -> dict:
    event = _usage_event("owned", (0, 0, 0), (0, 0, 0))
    event["params"]["tokenUsage"]["total"].update(
        totalTokens=0, cacheWriteInputTokens=0, reasoningOutputTokens=0
    )
    return event


def _admit_initial_pricing(
    owner, client, *, bind_primary: bool = True, agent_id: str | None = None
):
    from uuid import uuid4

    import httpx

    from omnigent.runner.launch_pricing import RunnerLaunchPricing

    context_id = uuid4().hex
    server = AsyncMock(spec_set=httpx.AsyncClient)
    server.post.return_value = httpx.Response(
        200,
        json={"context_id": context_id},
        request=httpx.Request("POST", "https://server.test/launch-pricing"),
    )
    pricing = RunnerLaunchPricing(server)
    assert not pricing.native_reporting_available("session")
    pricing.bind_admission("session", uuid4().hex)
    assert pricing.native_reporting_available("session")
    pricing.prepare_native(
        "session", owner, reserve_sequence=Mock(return_value=2**32), agent_id=agent_id
    )
    if bind_primary:
        owner.bind_primary_thread("owned")
        owner.bind_primary_thread("foreign")
    client._pricing_owner = owner
    return pricing, server, context_id


def _clear_hook_registration(server) -> dict:
    native._write_codex_policy_hooks_file(
        server.codex_home, server.bridge_dir, server.python_executable, initial_pricing=True
    )
    path = server.codex_home / "hooks.json"
    return {
        "key": f"{path}:session_start:0:0",
        "eventName": "sessionStart",
        "handlerType": "command",
        "command": native._codex_initial_pricing_hook(
            server.bridge_dir, server.python_executable, prepare_only=True
        )["command"],
        "async": False,
        "matcher": "^(startup|clear)$",
        "sourcePath": str(path),
        "source": "user",
        "displayOrder": 9,
        "enabled": True,
        "trustStatus": "trusted",
    }


def _clear_started(registration: dict, thread_id: str) -> dict:
    return {
        "method": "hook/started",
        "params": {
            "threadId": thread_id,
            "run": {
                "id": f"session-start:{registration['displayOrder']}:{registration['sourcePath']}",
                "eventName": "sessionStart",
                "handlerType": "command",
                "executionMode": "sync",
                "scope": "thread",
                "sourcePath": registration["sourcePath"],
                "source": "user",
                "displayOrder": registration["displayOrder"],
                "status": "running",
            },
        },
    }


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "disabled",
        "untrusted",
        "resume-matcher",
        "wildcard-matcher",
        "other-command",
        "other-key",
        "other-path",
        "other-source",
        "async",
        "other-handler",
        "invalid-order",
        "changed-declaration",
        "retired",
        "not-enabled",
    ],
)
async def test_clear_pricing_requires_the_exact_trusted_native_registration(
    owned_server, resumed_owner, fault: str | None
) -> None:
    registration = _clear_hook_registration(owned_server)
    changes = {
        "disabled": ("enabled", False),
        "untrusted": ("trustStatus", "untrusted"),
        "resume-matcher": ("matcher", "^resume$"),
        "wildcard-matcher": ("matcher", ".*"),
        "other-command": ("command", "unrelated-command"),
        "other-key": ("key", "other-handler"),
        "other-path": ("sourcePath", "/another/hooks.json"),
        "other-source": ("source", "project"),
        "async": ("async", True),
        "other-handler": ("handlerType", "mcpTool"),
        "invalid-order": ("displayOrder", True),
    }
    if fault in changes:
        key, value = changes[fault]
        registration[key] = value
    if fault == "changed-declaration":
        path = owned_server.codex_home / "hooks.json"
        payload = json.loads(path.read_text())
        payload["hooks"]["SessionStart"][0]["matcher"] = "^resume$"
        path.write_text(json.dumps(payload))
    owned_server.initial_pricing_hook = fault != "not-enabled"

    async def reply(method: str, params: dict) -> dict:
        assert method == "hooks/list" and params == {"cwds": [str(owned_server.cwd)]}
        if fault == "retired":
            resumed_owner.retire()
        return {"result": {"data": [{"cwd": str(owned_server.cwd), "hooks": [registration]}]}}

    await owned_server._bind_clear_pricing_hook(
        SimpleNamespace(request=AsyncMock(side_effect=reply))
    )
    assert (resumed_owner._fresh_start_hook is not None) is (fault is None)
    assert not resumed_owner._baselines and not resumed_owner._confirmations


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "before-rotation",
        "after-rotation",
        "other-id",
        "other-event",
        "other-handler",
        "async",
        "other-scope",
        "other-path",
        "other-source",
        "other-order",
        "completed",
        "completed-witness",
        "completed-failed",
        "completed-unknown",
        "prepare-completed",
        "hook-payload",
        "changed-file",
        "retired",
        "lifetime",
        "provider",
        "legacy",
        "nonzero-before-witness",
        "zero-before-witness",
        "unknown-baseline",
    ],
)
async def test_clear_lifecycle_witness_reaches_the_owned_reader_before_model_pricing(
    owned_server, resumed_owner, native_connection, fault: str | None
) -> None:
    from uuid import uuid4

    registration = _clear_hook_registration(owned_server)
    owned_server.initial_pricing_hook = True
    await owned_server._bind_clear_pricing_hook(
        SimpleNamespace(
            request=AsyncMock(
                return_value={
                    "result": {"data": [{"cwd": str(owned_server.cwd), "hooks": [registration]}]}
                }
            )
        )
    )
    assert resumed_owner._fresh_start_hook is not None
    client, websocket = native_connection
    pricing, server, context_id = _admit_initial_pricing(resumed_owner, client)
    rotation = fault in {"before-rotation", "after-rotation"}
    thread_id = "replacement" if rotation else "owned"
    session_id = "replacement-session" if rotation else "session"
    if rotation and fault != "before-rotation":
        pricing.bind_admission(session_id, uuid4().hex)
    if fault == "before-rotation":
        resumed_owner.begin_rotation(thread_id)
    if fault == "after-rotation":
        assert resumed_owner.activate_rotated_session(session_id, thread_id)
    event = _clear_started(registration, thread_id)
    changes = {
        "other-id": ("id", "session-start:another"),
        "other-event": ("eventName", "preModelRequest"),
        "other-handler": ("handlerType", "mcpTool"),
        "async": ("executionMode", "async"),
        "other-scope": ("scope", "turn"),
        "other-path": ("sourcePath", "/another/hooks.json"),
        "other-source": ("source", "project"),
        "other-order": ("displayOrder", True),
        "completed": ("status", "completed"),
    }
    if fault in changes:
        key, value = changes[fault]
        event["params"]["run"][key] = value
    if fault in {
        "completed-witness",
        "completed-failed",
        "completed-unknown",
        "prepare-completed",
    }:
        event["method"] = "hook/completed"
        event["params"]["run"]["status"] = "failed" if fault == "completed-failed" else "completed"
    if fault == "hook-payload":
        event = {"hook_event_name": "SessionStart", "source": "clear", "session_id": thread_id}
    elif fault == "changed-file":
        (owned_server.codex_home / "hooks.json").write_text("{}")
    elif fault == "retired":
        resumed_owner.retire()
    elif fault == "lifetime":
        pricing.forget_session(session_id)
    elif fault == "legacy":
        frame = resumed_owner.observe_usage(_usage_event(thread_id, (1, 0, 1), (1, 0, 1)))
        assert resumed_owner.usage_context_for_frame(session_id, thread_id, frame) == "legacy"
    elif fault == "nonzero-before-witness":
        resumed_owner.observe_usage(_usage_event(thread_id, (1, 0, 1), (1, 0, 1)))
    elif fault == "zero-before-witness":
        resumed_owner.observe_usage(_usage_event(thread_id, (0, 0, 0), (0, 0, 0)))
    elif fault in {"unknown-baseline", "completed-unknown"}:
        capture = resumed_owner.begin_resume_usage(thread_id)
        resumed_owner.finish_resume_usage(capture, None)

    async def reply(raw: str) -> None:
        await _send_resume_reply(
            websocket,
            raw,
            {
                "thread": {"id": thread_id},
                "modelProvider": "changed" if fault == "provider" else "omnigent_provider",
            },
            [],
        )

    websocket.send = reply
    if fault in {"prepare-completed", "before-rotation"}:
        await client.prepare_initial_pricing()
        assert json.loads(websocket.sent[-1])["params"] == {
            "threadId": thread_id,
            "excludeTurns": False,
        }
        assert thread_id not in resumed_owner._baselines
        assert not resumed_owner._resume_captures
        server.post.assert_not_awaited()
    await websocket.responses.put(json.dumps(event))
    async with asyncio.timeout(1):
        assert await anext(client.iter_events()) == event
    if fault == "before-rotation":
        assert resumed_owner._publisher_session == "session"
        assert resumed_owner._primary_thread_id == "owned"
        server.post.assert_not_awaited()
        pricing.bind_admission(session_id, uuid4().hex)
        assert resumed_owner.activate_rotated_session(session_id, thread_id)
    if fault not in {
        None,
        "before-rotation",
        "after-rotation",
        "provider",
        "zero-before-witness",
        "lifetime",
        "completed-witness",
        "prepare-completed",
    }:
        assert resumed_owner._baselines.get(thread_id) is None
        server.post.assert_not_awaited()
        return
    assert resumed_owner._baselines[thread_id] == NativeCodexUsageBaseline(0, 0, 0)
    server.post.assert_not_awaited()

    await client.publish_initial_pricing()
    if fault in {"provider", "legacy", "lifetime"}:
        server.post.assert_not_awaited()
        return
    server.post.assert_awaited_once()
    assert server.post.await_args.kwargs["json"]["baseline"] == {
        "input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert json.loads(websocket.sent[0])["params"]["threadId"] == thread_id
    frame = resumed_owner.observe_usage(_usage_event(thread_id, (1, 0, 1), (1, 0, 1)))
    assert (
        resumed_owner.usage_context_for_frame(session_id, thread_id, frame).context_id
        == context_id
    )


async def test_cancelled_pricing_preparation_keeps_the_boundary_unobserved(
    resumed_owner, native_connection
) -> None:
    client, websocket = native_connection
    _, server, _ = _admit_initial_pricing(resumed_owner, client)
    requested = asyncio.Event()

    async def pending(raw: str) -> None:
        requested.set()
        await asyncio.Event().wait()

    websocket.send = pending
    task = asyncio.create_task(client.prepare_initial_pricing())
    await requested.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not resumed_owner._baselines and not resumed_owner._resume_captures
    assert not client._pending_requests and not client._event_observers
    server.post.assert_not_awaited()


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "provider",
        "history",
        "missing-history",
        "active",
        "retired",
        "lifetime",
        "provider-at-hook",
        "legacy-before-hook",
        "early-zero",
        "no-launch-witness",
    ],
)
async def test_owned_empty_creation_can_publish_before_any_native_counter_exists(
    resumed_owner, native_connection, fault: str | None
) -> None:
    client, websocket = native_connection
    pricing, server, context_id = _admit_initial_pricing(resumed_owner, client, bind_primary=False)
    fresh = {
        "thread": {
            "id": "owned",
            "turns": [],
            "status": {"type": "idle"},
            "modelProvider": "omnigent_provider",
        },
    }
    if fault == "provider":
        fresh["thread"]["modelProvider"] = "other"
    elif fault == "history":
        fresh["thread"]["turns"] = [{"id": "earlier", "status": "completed"}]
    elif fault == "missing-history":
        fresh["thread"].pop("turns")
    elif fault == "active":
        fresh["thread"]["status"] = {"type": "active", "activeFlags": []}

    async def reply(raw: str) -> None:
        result = {
            "thread": {"id": "owned", "status": {"type": "active", "activeFlags": []}},
            "modelProvider": "other" if fault == "provider-at-hook" else "omnigent_provider",
        }
        await _send_resume_reply(websocket, raw, result, [])

    websocket.send = reply
    if fault == "retired":
        resumed_owner.retire()
    elif fault == "lifetime":
        pricing.forget_session("session")
    await websocket.responses.put(json.dumps({"method": "thread/started", "params": fresh}))
    assert (
        await forwarder.wait_for_thread_started(
            client,
            on_started=(
                None if fault == "no-launch-witness" else client.observe_initial_tui_thread
            ),
        )
        == "owned"
    )
    server.post.assert_not_awaited()
    if fault not in {None, "provider-at-hook", "legacy-before-hook", "early-zero"}:
        assert "owned" not in resumed_owner._baselines
        assert resumed_owner._primary_thread_id is None
        await client.publish_initial_pricing()
        server.post.assert_not_awaited()
        assert not websocket.sent
        return
    assert resumed_owner._baselines["owned"] == NativeCodexUsageBaseline(0, 0, 0)
    if fault == "early-zero":
        frame = resumed_owner.observe_usage(_complete_initial_zero())
        assert resumed_owner.usage_context_for_frame("session", "owned", frame) is None
        assert not resumed_owner._usage_modes
    if fault == "legacy-before-hook":
        frame = resumed_owner.observe_usage(_usage_event("owned", (1, 0, 1), (1, 0, 1)))
        assert resumed_owner.usage_context_for_frame("session", "owned", frame) == "legacy"
        await client.publish_initial_pricing()
        server.post.assert_not_awaited()
        assert not websocket.sent
        return
    await asyncio.gather(client.publish_initial_pricing(), client.publish_initial_pricing())
    if fault == "provider-at-hook":
        server.post.assert_not_awaited()
        assert resumed_owner._baselines["owned"] is None
        assert len(websocket.sent) == 1
        return
    assert [json.loads(raw)["method"] for raw in websocket.sent] == ["thread/resume"]
    assert json.loads(websocket.sent[0])["params"] == {
        "threadId": "owned",
        "excludeTurns": False,
    }
    server.post.assert_awaited_once()
    assert server.post.await_args.kwargs["json"]["baseline"] == {
        "input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    frame = resumed_owner.observe_usage(_usage_event("owned", (1, 0, 1), (1, 0, 1)))
    context = resumed_owner.usage_context_for_frame("session", "owned", frame)
    assert context.context_id == context_id


async def test_first_active_turn_can_publish_only_an_observed_complete_zero(
    resumed_owner, native_connection
) -> None:
    client, websocket = native_connection
    _, server, context_id = _admit_initial_pricing(resumed_owner, client)
    early = _complete_initial_zero()
    early_posts = _RecordingClient()
    early_usage = forwarder._SessionUsageCoalescer(
        early_posts, "session", pricing_owner=resumed_owner
    )
    early_usage.record(early["params"], pricing_frame=resumed_owner.observe_usage(early))
    await early_usage.flush()
    assert early_posts.posts[0][1]["data"] == {"context_tokens": 0, "context_window": 258400}
    assert not resumed_owner._usage_modes
    result = {
        "thread": {"id": "owned", "status": {"type": "active", "activeFlags": []}},
        "modelProvider": "omnigent_provider",
    }

    async def reply(raw: str) -> None:
        snapshot = (
            [] if json.loads(raw)["params"].get("excludeTurns") else [_complete_initial_zero()]
        )
        await _send_resume_reply(
            websocket,
            raw,
            result,
            [
                {"method": "turn/started", "params": {"threadId": "owned"}},
                *snapshot,
            ],
        )

    websocket.send = reply
    await asyncio.gather(client.publish_initial_pricing(), client.publish_initial_pricing())
    server.post.assert_awaited_once()
    assert [json.loads(raw) for raw in websocket.sent] == [
        {
            "id": 1,
            "method": "thread/resume",
            "params": {"threadId": "owned", "excludeTurns": False},
        }
    ]
    assert server.post.await_args.kwargs["json"]["baseline"] == {
        "input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert not client._event_observers and not client._pending_requests
    assert resumed_owner._initial_usage_capture is None
    paid = _usage_event("owned", (4, 1, 2), (4, 1, 2))
    frame = resumed_owner.observe_usage(paid)
    posts = _RecordingClient()
    usage = forwarder._SessionUsageCoalescer(posts, "session", pricing_owner=resumed_owner)
    usage.record(paid["params"], pricing_frame=frame)
    await usage.flush()
    assert posts.posts[0][1]["data"]["launch_pricing_context_id"] == context_id
    assert posts.posts[0][1]["data"]["cumulative_input_tokens"] == 4


@pytest.mark.parametrize(
    "fault",
    [
        "inputTokens",
        "cachedInputTokens",
        "cacheWriteInputTokens",
        "outputTokens",
        "reasoningOutputTokens",
        "totalTokens",
        "missing-cache-write",
        "boolean",
        "last-only",
        "invalid-first",
        "provider",
        "thread",
        "retired",
        "admission",
    ],
)
async def test_initial_probe_cannot_adopt_nonzero_incomplete_or_foreign_counters(
    resumed_owner, native_connection, fault: str
) -> None:
    client, websocket = native_connection
    pricing, server, _ = _admit_initial_pricing(resumed_owner, client)
    result = {"thread": {"id": "owned"}, "modelProvider": "omnigent_provider"}
    initial = _complete_initial_zero()
    total = initial["params"]["tokenUsage"]["total"]
    if fault in total:
        total[fault] = 1
    elif fault == "missing-cache-write":
        total.pop("cacheWriteInputTokens")
    elif fault == "boolean":
        total["totalTokens"] = False
    elif fault == "last-only":
        initial["params"]["tokenUsage"].pop("total")
    events = [initial]
    if fault == "invalid-first":
        invalid = _complete_initial_zero()
        invalid["params"]["tokenUsage"]["total"]["outputTokens"] = "0"
        events.insert(0, invalid)
    elif fault == "provider":
        result["modelProvider"] = "foreign"
    elif fault == "thread":
        result["thread"]["id"] = "foreign"

    async def reply(raw: str) -> None:
        if fault == "retired":
            resumed_owner.retire()
        elif fault == "admission":
            pricing.forget_session("session")
        await _send_resume_reply(websocket, raw, result, events)

    websocket.send = reply
    await client.publish_initial_pricing()
    server.post.assert_not_awaited()
    assert not resumed_owner._usage_contexts
    assert not client._event_observers and not client._pending_requests
    assert resumed_owner._initial_usage_capture is None
    await client.publish_initial_pricing()
    assert len(websocket.sent) == 1, "a later frame must not repair the original boundary"


@pytest.mark.parametrize("growth_before_ack", [False, True])
async def test_initial_zero_waits_for_ack_but_nonzero_fallback_fixes_legacy_first(
    resumed_owner, native_connection, growth_before_ack: bool
) -> None:
    client, websocket = native_connection
    _, server, context_id = _admit_initial_pricing(resumed_owner, client)
    entered, release = asyncio.Event(), asyncio.Event()
    response = server.post.return_value

    async def pending_ack(*args, **kwargs):
        entered.set()
        await release.wait()
        return response

    server.post.side_effect = pending_ack

    async def reply(raw: str) -> None:
        await _send_resume_reply(
            websocket,
            raw,
            {"thread": {"id": "owned"}, "modelProvider": "omnigent_provider"},
            [_complete_initial_zero()],
        )

    websocket.send = reply
    task = asyncio.create_task(client.publish_initial_pricing())
    try:
        async with asyncio.timeout(2):
            await entered.wait()
        seeded = client._events.get_nowait()
        posts = _RecordingClient()
        usage = forwarder._SessionUsageCoalescer(posts, "session", pricing_owner=resumed_owner)
        usage.record(seeded["params"], pricing_frame=seeded.pricing_frame)
        await usage.flush()
        assert posts.posts[0][1]["data"] == {"context_tokens": 0, "context_window": 258400}
        assert not resumed_owner._usage_modes
        paid = _usage_event("owned", (4, 1, 2), (4, 1, 2))
        if growth_before_ack:
            usage.record(paid["params"], pricing_frame=resumed_owner.observe_usage(paid))
            await usage.flush()
            assert resumed_owner._usage_modes[("session", "owned")] == "legacy"
        release.set()
        await task
        usage.record(paid["params"], pricing_frame=resumed_owner.observe_usage(paid))
        await usage.flush()
        if growth_before_ack:
            assert not resumed_owner._usage_contexts
            assert all("launch_pricing_context_id" not in body["data"] for _, body in posts.posts)
        else:
            assert posts.posts[-1][1]["data"]["launch_pricing_context_id"] == context_id
    finally:
        release.set()
        await task


async def test_cancelled_initial_probe_cleans_up_and_cannot_change_its_boundary(
    resumed_owner, native_connection
) -> None:
    client, websocket = native_connection
    _, server, _ = _admit_initial_pricing(resumed_owner, client)
    entered = asyncio.Event()

    async def pending_request(raw: str) -> None:
        entered.set()
        await asyncio.Event().wait()

    websocket.send = pending_request
    task = asyncio.create_task(client.publish_initial_pricing())
    async with asyncio.timeout(2):
        await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert resumed_owner._initial_usage_capture is None
    assert not client._event_observers and not client._pending_requests
    assert resumed_owner._baselines["owned"] is None
    await client.publish_initial_pricing()
    server.post.assert_not_awaited()


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "completed",
        "pending-admission",
        "fork",
        "missing-fork",
        "history",
        "missing-history",
        "active",
        "foreign-parent",
        "foreign-provider",
        "missing-provider",
        "changed-file",
        "untrusted-hook",
        "wrong-event",
        "wrong-hook-id",
        "async",
        "wrong-path",
        "failed-hook",
        "no-birth",
        "hook-payload",
        "nonzero-before-hook",
        "unknown-baseline",
        "legacy",
        "retired",
        "parent-lifetime",
        "child-lifetime",
        "new-process",
        "wrong-confirmation-provider",
        "no-admitter",
        "delayed-birth",
        "delayed-active",
        "delayed-fork",
        "delayed-missing-fork",
        "delayed-history",
        "delayed-missing-history",
        "delayed-completed-hook",
        "delayed-nonzero",
        "delayed-legacy",
        "delayed-changed-file",
        "delayed-parent-lifetime",
        "delayed-child-lifetime",
        "delayed-cancelled",
    ],
)
async def test_child_creation_requires_native_birth_and_the_trusted_lifecycle(
    owned_server, resumed_owner, native_connection, fault: str | None
) -> None:
    from uuid import uuid4

    import httpx

    from omnigent._wrapper_labels import CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY
    from omnigent.runner.session_init_protocol import SESSION_INIT_PROTOCOL_VERSION

    client, websocket = native_connection
    pricing, server, parent_context = _admit_initial_pricing(
        resumed_owner, client, agent_id=None if fault == "no-admitter" else "agent"
    )
    resumed_owner.note_fresh_thread("owned")
    parent_binding = resumed_owner.confirm_thread(
        "owned", {"result": {"thread": {"id": "owned", "modelProvider": "omnigent_provider"}}}
    )
    assert await resumed_owner.publish_thread(parent_binding) == parent_context
    registration = _clear_hook_registration(owned_server)
    child_registration = {
        **registration,
        "key": registration["key"].replace(":session_start:", ":subagent_start:"),
        "eventName": "subagentStart",
        "matcher": None,
        "displayOrder": 10,
        "trustStatus": "untrusted" if fault == "untrusted-hook" else "trusted",
    }
    owned_server.initial_pricing_hook = True
    await owned_server._bind_clear_pricing_hook(
        SimpleNamespace(
            request=AsyncMock(
                return_value={
                    "result": {
                        "data": [
                            {
                                "cwd": str(owned_server.cwd),
                                "hooks": [registration, child_registration],
                            }
                        ]
                    }
                }
            )
        )
    )
    assert (resumed_owner._child_start_hook is not None) is (fault != "untrusted-hook")
    child_id, thread_id, child_context = "child-session", "native-child", uuid4().hex
    delayed = fault is not None and fault.startswith("delayed-")
    response_body = {
        "queued": False,
        "child_session_id": child_id,
        "session_init": {
            "protocol_version": SESSION_INIT_PROTOCOL_VERSION,
            "server_version": "0.6.0.dev0",
            "session_id": child_id,
            "agent_id": "agent",
            "launch_pricing_admission_id": uuid4().hex,
            "snapshot": {
                "created_at": 1,
                "updated_at": 1,
                "parent_session_id": "session",
                "labels": {CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: thread_id},
            },
        },
    }
    entered, release = asyncio.Event(), asyncio.Event()

    class AdmissionClient(_RecordingClient):
        async def post(self, url, *, json, timeout=None):
            result = await super().post(url, json=json, timeout=timeout)
            if json["type"] == "external_codex_subagent_start":
                entered.set()
                if fault == "pending-admission":
                    await release.wait()
                return httpx.Response(
                    202,
                    json=response_body,
                    request=httpx.Request("POST", "https://server.test" + url),
                )
            return result

    posts = AdmissionClient()
    state = forwarder._CodexForwarderState(
        parent_session_id="session", pricing_owner=resumed_owner
    )
    parent_usage = forwarder._SessionUsageCoalescer(posts, "session", pricing_owner=resumed_owner)
    tracker = forwarder._CodexElicitationTaskTracker()
    birth = {
        "method": "thread/started",
        "params": {
            "thread": {
                "id": thread_id,
                "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "owned"}}},
                "forkedFromId": None,
                "modelProvider": "omnigent_provider",
                "turns": [],
                "status": {"type": "idle"},
            }
        },
    }
    thread = birth["params"]["thread"]
    if fault == "fork":
        thread["forkedFromId"] = "owned"
    elif fault == "missing-fork":
        thread.pop("forkedFromId")
    elif fault == "history":
        thread["turns"] = [{"id": "inherited", "status": "completed"}]
    elif fault == "missing-history":
        thread.pop("turns")
    elif fault == "active":
        thread["status"] = {"type": "active", "activeFlags": []}
    elif fault == "foreign-parent":
        thread["source"]["subAgent"]["thread_spawn"]["parent_thread_id"] = "foreign"
    elif fault == "foreign-provider":
        thread["modelProvider"] = "foreign"
    elif fault == "missing-provider":
        thread.pop("modelProvider")

    async def receive(event):
        await websocket.responses.put(json.dumps(event))
        async with asyncio.timeout(1):
            observed = await anext(client.iter_events())
        assert observed == event
        return observed

    admission_task = None
    try:
        if fault != "no-birth" and not delayed:
            observed = await receive(birth)
            admission_task = asyncio.create_task(
                forwarder._handle_event(
                    posts,
                    session_id="session",
                    bridge_dir=owned_server.bridge_dir,
                    event=observed,
                    usage_coalescer=parent_usage,
                    elicitation_tracker=tracker,
                    expected_thread_id="owned",
                    forwarder_state=state,
                )
            )
            if fault == "pending-admission":
                async with asyncio.timeout(1):
                    await entered.wait()
                assert child_id not in resumed_owner._session_publishers
            else:
                await admission_task
        if fault == "changed-file":
            (owned_server.codex_home / "hooks.json").write_text("{}")
        elif fault == "nonzero-before-hook":
            await receive(_usage_event(thread_id, (1, 0, 1), (1, 0, 1)))
        elif fault == "unknown-baseline":
            capture = resumed_owner.begin_resume_usage(thread_id)
            resumed_owner.finish_resume_usage(capture, None)
        elif fault == "legacy":
            assert resumed_owner.usage_context_for_frame(child_id, thread_id, None) == "legacy"
        elif fault == "retired":
            resumed_owner.retire()
        elif fault == "parent-lifetime":
            pricing.forget_session("session")
        elif fault == "child-lifetime":
            pricing.forget_session(child_id)
        elif fault == "new-process":
            resumed_owner.process = SimpleNamespace(returncode=None)

        event = _clear_started(child_registration, thread_id)
        event["params"]["run"]["eventName"] = "subagentStart"
        event["params"]["run"]["id"] = event["params"]["run"]["id"].replace(
            "session-start:", "subagent-start:"
        )
        if fault in {"completed", "delayed-completed-hook"}:
            event["method"] = "hook/completed"
            event["params"]["run"]["status"] = "completed"
        elif fault == "wrong-event":
            event["params"]["run"]["eventName"] = "sessionStart"
        elif fault == "wrong-hook-id":
            event["params"]["run"]["id"] = "another-hook"
        elif fault == "async":
            event["params"]["run"]["executionMode"] = "async"
        elif fault == "wrong-path":
            event["params"]["run"]["sourcePath"] = "/another/hooks.json"
        elif fault == "failed-hook":
            event["method"] = "hook/completed"
            event["params"]["run"]["status"] = "failed"
        elif fault == "hook-payload":
            event = {"hook_event_name": "SubagentStart", "session_id": thread_id}
        observed_start = await receive(event)
        witnessed = fault in {
            None,
            "completed",
            "pending-admission",
            "child-lifetime",
            "wrong-confirmation-provider",
        }
        assert (
            resumed_owner._baselines.get(thread_id) == NativeCodexUsageBaseline(0, 0, 0)
        ) is witnessed
        assert (
            resumed_owner._publisher_session == "session"
            and resumed_owner._primary_thread_id == "owned"
        )
        server.post.assert_awaited_once()

        async def reply(raw):
            requested = json.loads(raw)["params"]["threadId"]
            snapshot = {"id": requested}
            if delayed and requested == thread_id:
                snapshot = copy.deepcopy(thread)
                if fault == "delayed-active":
                    snapshot["status"] = {"type": "active", "activeFlags": []}
                    snapshot["turns"] = [
                        {
                            "id": "first-turn",
                            "status": "inProgress",
                            "items": [{"type": "userMessage", "content": []}],
                        }
                    ]
                elif fault == "delayed-fork":
                    snapshot["forkedFromId"] = "owned"
                elif fault == "delayed-missing-fork":
                    snapshot.pop("forkedFromId")
                elif fault == "delayed-history":
                    snapshot["turns"] = [{"id": "earlier", "status": "completed"}]
                elif fault == "delayed-missing-history":
                    snapshot.pop("turns")
            await _send_resume_reply(
                websocket,
                raw,
                {
                    "thread": snapshot,
                    "modelProvider": "foreign"
                    if fault == "wrong-confirmation-provider"
                    else "omnigent_provider",
                },
                [],
            )

        websocket.send = reply
        if delayed:
            state.codex_client = client
            await forwarder._handle_event(
                posts,
                session_id="session",
                bridge_dir=owned_server.bridge_dir,
                event=observed_start,
                usage_coalescer=parent_usage,
                elicitation_tracker=tracker,
                expected_thread_id="owned",
                forwarder_state=state,
            )
            assert state.session_for_child_thread(thread_id) == child_id
            if fault == "delayed-nonzero":
                await receive(_usage_event(thread_id, (1, 0, 1), (1, 0, 1)))
            elif fault == "delayed-legacy":
                assert resumed_owner.usage_context_for_frame(child_id, thread_id, None) == "legacy"
            elif fault == "delayed-changed-file":
                (owned_server.codex_home / "hooks.json").write_text("{}")
            elif fault == "delayed-parent-lifetime":
                pricing.forget_session("session")
            elif fault == "delayed-child-lifetime":
                pricing.forget_session(child_id)
            elif fault == "delayed-cancelled":
                websocket.send = AsyncMock(side_effect=asyncio.CancelledError)
            if fault == "delayed-cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await client.prepare_initial_pricing()
                websocket.send = reply
            else:
                await client.prepare_initial_pricing()
            assert (
                resumed_owner._baselines.get(thread_id) == NativeCodexUsageBaseline(0, 0, 0)
            ) is (fault in {"delayed-birth", "delayed-active"})
        server.post.return_value = httpx.Response(
            200,
            json={"context_id": child_context},
            request=httpx.Request("POST", "https://server.test"),
        )
        publish = asyncio.create_task(client.publish_initial_pricing())
        if fault == "pending-admission":
            async with asyncio.timeout(1):
                while not resumed_owner._child_admissions.get(thread_id):
                    await asyncio.sleep(0)
            assert not publish.done()
            server.post.assert_awaited_once()
            release.set()
            await admission_task
        await publish
        accepted = fault in {
            None,
            "completed",
            "pending-admission",
            "delayed-birth",
            "delayed-active",
        }
        assert server.post.await_count == (2 if accepted else 1)
        if fault == "retired":
            assert not resumed_owner.is_current(parent_binding)
        else:
            assert resumed_owner._confirmations["owned"] is parent_binding
        if not accepted:
            assert not any(
                c.session_id == child_id for c in resumed_owner._usage_contexts.values()
            )
            return
        report = server.post.await_args.kwargs["json"]
        assert server.post.await_args.args == (f"/v1/sessions/{child_id}/launch-pricing",)
        assert report["baseline"] == NativeCodexUsageBaseline(0, 0, 0).as_report()
        assert report["identity"]["rates"]["input_per_million"] == 7
        usage = _usage_event(thread_id, (8, 2, 3), (8, 2, 3))
        usage["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 1
        observed = await receive(usage)
        await forwarder._handle_event(
            posts,
            session_id="session",
            bridge_dir=owned_server.bridge_dir,
            event=observed,
            usage_coalescer=parent_usage,
            elicitation_tracker=tracker,
            expected_thread_id="owned",
            forwarder_state=state,
        )
        data = posts.posts[-1][1]["data"]
        assert posts.posts[-1][0] == f"/v1/sessions/{child_id}/events"
        assert data["launch_pricing_context_id"] == child_context != parent_context
        assert data["cumulative_input_tokens"] == 8
        assert data["cumulative_cache_read_input_tokens"] == 2
        assert data["cumulative_output_tokens"] == 3
        assert data["cumulative_cache_creation_input_tokens"] == 1
    finally:
        release.set()
        if admission_task is not None:
            await admission_task
        await tracker.close()
        await state.close_child_streams()
