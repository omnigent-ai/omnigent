"""Regression: session usage must be priced by the ACTUAL provider, not the
harness DEFAULT provider.

Custom pricing is resolved through
``omnigent.llms.context_window.fetch_model_pricing_with_provider``. In the relay
accounting path (``_accumulate_session_usage``), the rate must come from the
provider the session was actually launched with (a named provider selected via
``executor.auth: {type: provider, name: ...}``), not the family DEFAULT.

When two providers serve the same family (anthropic) at different custom rates
and a session is bound to the *non-default* named one, its persisted
``total_cost_usd`` must reflect the NAMED provider's rate. This test binds a
session's agent to the expensive named provider, drives one real relay
accounting turn, and asserts the persisted cost is the NAMED rate, not the
cheaper DEFAULT rate.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest

from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests.server.helpers import build_agent_bundle

# Two providers serving the SAME family (anthropic / claude-sdk) at DIFFERENT
# per-million custom rates: ``cheap-default`` is the family default,
# ``expensive-named`` a non-default provider a session may launch with.
_CHEAP_INPUT_PER_M = 1.0
_CHEAP_OUTPUT_PER_M = 2.0
_EXPENSIVE_INPUT_PER_M = 10.0
_EXPENSIVE_OUTPUT_PER_M = 20.0

_PROVIDER_CONFIG: dict[str, Any] = {
    "providers": {
        "cheap-default": {
            "kind": "key",
            "default": True,
            "anthropic": {
                "base_url": "https://cheap.example/v1",
                "api_key": "cheap-key",
                "pricing": {
                    "input_per_million": _CHEAP_INPUT_PER_M,
                    "output_per_million": _CHEAP_OUTPUT_PER_M,
                },
            },
        },
        "expensive-named": {
            "kind": "key",
            # NOT default — the named provider a session is launched with.
            "anthropic": {
                "base_url": "https://expensive.example/v1",
                "api_key": "expensive-key",
                "pricing": {
                    "input_per_million": _EXPENSIVE_INPUT_PER_M,
                    "output_per_million": _EXPENSIVE_OUTPUT_PER_M,
                },
            },
        },
    }
}

_INPUT_TOKENS = 1_000_000
_OUTPUT_TOKENS = 1_000_000
# What the session SHOULD cost: the named provider's rate.
_EXPECTED_NAMED_COST = (
    _INPUT_TOKENS * _EXPENSIVE_INPUT_PER_M / 1_000_000
    + _OUTPUT_TOKENS * _EXPENSIVE_OUTPUT_PER_M / 1_000_000
)
# What the buggy default-provider lookup produces (the wrong, cheaper cost).
_DEFAULT_PROVIDER_COST = (
    _INPUT_TOKENS * _CHEAP_INPUT_PER_M / 1_000_000
    + _OUTPUT_TOKENS * _CHEAP_OUTPUT_PER_M / 1_000_000
)


async def _create_agent_with_named_provider(client: httpx.AsyncClient) -> dict[str, Any]:
    """Create an agent bound to the ``expensive-named`` provider via
    ``executor.auth`` and return its metadata."""
    bundle = build_agent_bundle(
        name="named-provider-agent",
        executor={
            "config": {"harness": "claude-sdk"},
            "auth": {"type": "provider", "name": "expensive-named"},
        },
    )
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert resp.status_code == 201, f"agent create failed: {resp.status_code} {resp.text}"
    owning_session_id = resp.json()["session_id"]
    agent_resp = await client.get(f"/v1/sessions/{owning_session_id}/agent")
    assert agent_resp.status_code == 200, agent_resp.text
    return agent_resp.json()


async def _create_session(client: httpx.AsyncClient, agent_id: str) -> dict[str, Any]:
    resp = await client.post("/v1/sessions", json={"agent_id": agent_id})
    assert resp.status_code == 201, f"session create failed: {resp.status_code} {resp.text}"
    return resp.json()


def _read_session_usage(db_uri: str, session_id: str) -> dict[str, Any]:
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    return dict(conv.session_usage) if conv and conv.session_usage else {}


async def test_named_provider_session_priced_at_named_rate_not_default(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session launched with a named, non-default provider is priced at the
    named provider's custom rate — not the harness default provider's rate.
    """
    from omnigent.server.routes import sessions as sessions_routes

    # The catalog must not supply a competing price — provider-config custom
    # pricing is the only source under test.
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: None,
    )
    # Both the create-time provider resolution and the accounting path read the
    # provider config via load_config(); serve our two-provider config.
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: _PROVIDER_CONFIG,
    )

    agent = await _create_agent_with_named_provider(client)
    session = await _create_session(client, agent["id"])

    # Drive one real relay accounting turn (the ``response.completed`` usage the
    # relay loop feeds to _accumulate_session_usage).
    sessions_routes._accumulate_session_usage(
        {
            "usage": {
                "input_tokens": _INPUT_TOKENS,
                "output_tokens": _OUTPUT_TOKENS,
                "model": "claude-sonnet-4-6",
            }
        },
        session["id"],
        SqlAlchemyConversationStore(db_uri),
    )

    usage = _read_session_usage(db_uri, session["id"])
    cost = usage.get("total_cost_usd")
    assert cost is not None, f"turn was not priced at all: {usage}"

    # The bug: cost comes out at the default provider's rate. Guard against it
    # explicitly so a regression is legible, then assert the correct contract.
    assert cost != pytest.approx(_DEFAULT_PROVIDER_COST), (
        "session was priced at the DEFAULT provider's rate "
        f"({_DEFAULT_PROVIDER_COST}) instead of the named provider it was "
        f"launched with — Wrong provider used for pricing. usage={usage}"
    )
    assert cost == pytest.approx(_EXPECTED_NAMED_COST), (
        f"expected named-provider cost {_EXPECTED_NAMED_COST}, got {cost}. usage={usage}"
    )


@pytest.mark.parametrize("usage_path", ["relay", "native"])
@pytest.mark.parametrize("saved_harness", ["claude-sdk", "codex-native"])
@pytest.mark.parametrize("snapshot_state", ["saved", "unbound", "legacy", "malformed"])
def test_accounting_uses_saved_inference_provider_and_harness(
    monkeypatch: pytest.MonkeyPatch,
    usage_path: str,
    saved_harness: str,
    snapshot_state: str,
) -> None:
    """A saved binding survives bundle changes; sessions without one keep legacy pricing."""
    from types import SimpleNamespace

    from omnigent.onboarding.provider_config import load_providers
    from omnigent.server.routes._sessions import orchestration

    config = copy.deepcopy(_PROVIDER_CONFIG)
    for name, rates in (("cheap-default", (4.0, 8.0)), ("expensive-named", (40.0, 80.0))):
        config["providers"][name]["openai"] = {
            "base_url": "https://provider.example/v1",
            "api_key": "test-key",
            "pricing": {"input_per_million": rates[0], "output_per_million": rates[1]},
        }
    runtime_config = copy.deepcopy(config)
    runtime_config["inference"] = {
        "harnesses": {saved_harness: {"provider": "expensive-named"}}
        if snapshot_state == "saved"
        else {}
    }
    snapshot = {"harness": saved_harness, "runtime_config": runtime_config}
    if snapshot_state == "malformed":
        snapshot["runtime_config"] = None
    current_harness = "codex-native" if saved_harness == "claude-sdk" else "claude-sdk"
    conv = SimpleNamespace(
        id="pricing-session",
        root_conversation_id="pricing-session",
        project_id=None,
        agent_id="updated-agent",
        sub_agent_name=None,
        session_usage={},
        inference_snapshot=None if snapshot_state == "legacy" else snapshot,
    )
    captured: dict[str, Any] = {}
    store = SimpleNamespace(
        get_conversation=lambda _: conv,
        increment_session_usage=lambda _, delta: captured.update(delta) or captured,
        set_session_usage=lambda _, usage, **_options: captured.update(usage) or {},
        # No owner grant: the native path writes usage without a daily-cost row.
        get_session_owner_authority=lambda _: None,
    )
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _: current_harness)
    monkeypatch.setattr(
        orchestration,
        "_resolve_session_provider_entry",
        lambda _: load_providers(config)["cheap-default"],
    )
    monkeypatch.setattr(orchestration, "_record_daily_cost", lambda *args: None)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", lambda: config)
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda _: None)
    model = "pricing-fixture-model"

    if usage_path == "relay":
        orchestration._accumulate_session_usage(
            {
                "usage": {
                    "input_tokens": _INPUT_TOKENS,
                    "output_tokens": _OUTPUT_TOKENS,
                    "model": model,
                }
            },
            conv.id,
            store,
        )
    else:
        orchestration._persist_native_cumulative_usage(
            conv.id,
            {
                "cumulative_input_tokens": _INPUT_TOKENS,
                "cumulative_output_tokens": _OUTPUT_TOKENS,
                "model": model,
            },
            store,
        )

    expected = (
        (30.0 if saved_harness == "claude-sdk" else 120.0)
        if snapshot_state == "saved"
        else (3.0 if current_harness == "claude-sdk" else 12.0)
    )
    assert captured["total_cost_usd"] == pytest.approx(expected)
    assert captured["by_model"][model]["total_cost_usd"] == pytest.approx(expected)


def test_resolve_session_provider_entry_resolves_nested_sub_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A NESTED sub-agent session prices on its own named provider.

    A sub-agent session's turns must price on the sub-agent's executor auth,
    resolved by a recursive spec search (as the policy builder does). A sub-agent
    nested below a direct child must still resolve its own provider rather than
    falling back to the root's — a shallow direct-children lookup would re-acquire
    the default-provider mispricing this change fixes for exactly those sessions.
    """
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.orchestration import (
        _resolve_session_provider_entry,
    )
    from omnigent.spec.types import AgentSpec, ExecutorSpec, ProviderAuth

    leaf = AgentSpec(
        spec_version=1,
        name="leaf",
        executor=ExecutorSpec(
            auth=ProviderAuth(name="expensive-named"), config={"harness": "claude-sdk"}
        ),
    )
    mid = AgentSpec(
        spec_version=1,
        name="mid",
        executor=ExecutorSpec(config={"harness": "claude-sdk"}),
        sub_agents=[leaf],
    )
    root = AgentSpec(
        spec_version=1,
        name="root",
        executor=ExecutorSpec(
            auth=ProviderAuth(name="cheap-default"), config={"harness": "claude-sdk"}
        ),
        sub_agents=[mid],
    )

    agent = SimpleNamespace(
        id="a1", bundle_location="loc", session_id=None, operator_authored=True
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_store",
        lambda: SimpleNamespace(get=lambda _agent_id: agent),
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_cache",
        lambda: SimpleNamespace(load=lambda *a, **k: SimpleNamespace(spec=root)),
    )
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: _PROVIDER_CONFIG,
    )

    conv = SimpleNamespace(id="s1", agent_id="a1", sub_agent_name="leaf")
    entry = _resolve_session_provider_entry(conv)

    assert entry is not None, "nested sub-agent provider did not resolve"
    assert entry.name == "expensive-named", (
        f"nested sub-agent priced on {entry.name!r}, not its own provider — a "
        "shallow direct-children lookup fell back to the root's provider"
    )


def test_resolve_session_provider_entry_does_not_expand_user_bundle_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistent user bundle must not env-expand during pricing lookup.

    ``session_id is None`` alone does not make a bundle operator-authored: a
    user-uploaded agent can have no session yet still be tenant input. The
    resolver must gate env expansion on ``operator_authored`` so a tenant's
    ``${VAR}`` never captures a server secret into the cached spec.
    """
    from types import SimpleNamespace

    from omnigent.entities.agent import Agent
    from omnigent.server.routes._sessions.orchestration import (
        _resolve_session_provider_entry,
    )
    from omnigent.spec.types import AgentSpec, ExecutorSpec, ProviderAuth

    spec = AgentSpec(
        spec_version=1,
        name="user-agent",
        executor=ExecutorSpec(
            auth=ProviderAuth(name="expensive-named"), config={"harness": "claude-sdk"}
        ),
    )
    agent = Agent(id="a1", created_at=0, name="user-agent", bundle_location="loc", kind="user")
    assert agent.session_id is None and agent.operator_authored is False

    captured: dict[str, Any] = {}

    def _fake_load(agent_id: str, bundle_location: str, *, expand_env: bool) -> Any:
        captured["expand_env"] = expand_env
        return SimpleNamespace(spec=spec)

    monkeypatch.setattr(
        "omnigent.runtime.get_agent_store",
        lambda: SimpleNamespace(get=lambda _agent_id: agent),
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_cache",
        lambda: SimpleNamespace(load=_fake_load),
    )
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: _PROVIDER_CONFIG,
    )

    conv = SimpleNamespace(id="s1", agent_id="a1", sub_agent_name=None)
    _resolve_session_provider_entry(conv)

    assert captured.get("expand_env") is False, (
        "pricing lookup expanded env for a non-operator-authored user bundle; "
        "a tenant ${VAR} could capture a server secret into the cached spec"
    )


async def test_native_cumulative_usage_priced_at_named_provider_rate(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The native cumulative path (claude-native / codex-native) prices the named provider too.

    ``_persist_native_cumulative_usage`` is the second accounting site. It has
    no authoritative cost in this report, so the session's own provider rate
    must price the reported token totals.
    """
    from omnigent.server.routes._sessions.orchestration import (
        _persist_native_cumulative_usage,
    )

    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: None,
    )
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: _PROVIDER_CONFIG,
    )

    agent = await _create_agent_with_named_provider(client)
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="native-named", agent_id=agent["id"])

    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": _INPUT_TOKENS,
            "cumulative_output_tokens": _OUTPUT_TOKENS,
            "model": "claude-sonnet-4-6",
        },
        store,
    )

    cost = _read_session_usage(db_uri, conv.id).get("total_cost_usd")
    assert cost is not None, "native turn was not priced at all"
    assert cost != pytest.approx(_DEFAULT_PROVIDER_COST)
    assert cost == pytest.approx(_EXPECTED_NAMED_COST)


def test_resolve_session_provider_entry_keeps_default_for_unnamed_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sessions without a named ProviderAuth keep the default-provider fallback.

    Pre-existing sessions and agents that pin no provider must resolve to
    ``None`` so the harness-default lookup still prices them as before.
    """
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.orchestration import (
        _resolve_session_provider_entry,
    )
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    spec = AgentSpec(
        spec_version=1,
        name="unpinned",
        executor=ExecutorSpec(config={"harness": "claude-sdk"}),
    )
    agent = SimpleNamespace(
        id="a1", bundle_location="loc", session_id=None, operator_authored=True
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_store",
        lambda: SimpleNamespace(get=lambda _agent_id: agent),
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_cache",
        lambda: SimpleNamespace(load=lambda *a, **k: SimpleNamespace(spec=spec)),
    )
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: _PROVIDER_CONFIG,
    )

    assert (
        _resolve_session_provider_entry(
            SimpleNamespace(id="s1", agent_id="a1", sub_agent_name=None)
        )
        is None
    )
    # A session with no bound agent (e.g. a legacy row) also keeps the fallback.
    assert (
        _resolve_session_provider_entry(
            SimpleNamespace(id="s2", agent_id=None, sub_agent_name=None)
        )
        is None
    )


def test_resolve_session_provider_entry_warns_once_for_unconfigured_name(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A named provider missing from config falls back, but is never silent.

    Pricing reverts to the default provider in this case, which is exactly the
    mispricing this change removes, so the fallback must be operator-visible
    and must not spam the per-usage-event path.
    """
    import logging
    from types import SimpleNamespace

    from omnigent.server.routes._sessions import orchestration
    from omnigent.spec.types import AgentSpec, ExecutorSpec, ProviderAuth

    spec = AgentSpec(
        spec_version=1,
        name="missing-provider",
        executor=ExecutorSpec(
            auth=ProviderAuth(name="not-configured-anywhere"),
            config={"harness": "claude-sdk"},
        ),
    )
    agent = SimpleNamespace(
        id="a-missing", bundle_location="loc", session_id=None, operator_authored=True
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_store",
        lambda: SimpleNamespace(get=lambda _agent_id: agent),
    )
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_cache",
        lambda: SimpleNamespace(load=lambda *a, **k: SimpleNamespace(spec=spec)),
    )
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: _PROVIDER_CONFIG,
    )
    # Ambient detection must not turn a missing name into a hit in a test run.
    monkeypatch.setattr("omnigent.onboarding.detected.detect_providers", list)
    from omnigent.db.workspace_cache import WorkspaceScopedSet

    monkeypatch.setattr(orchestration, "_WARNED_PRICING_LOOKUPS", WorkspaceScopedSet())

    conv = SimpleNamespace(id="s-missing", agent_id="a-missing", sub_agent_name=None)
    with caplog.at_level(logging.WARNING):
        assert orchestration._resolve_session_provider_entry(conv) is None
        assert orchestration._resolve_session_provider_entry(conv) is None

    warnings = [r for r in caplog.records if "not-configured-anywhere" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
