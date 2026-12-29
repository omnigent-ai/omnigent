"""Live-server regression: a ``system.ai.<model>`` id that the Databricks catalog
publishes under that exact key is priced. The lookup only tried the
``databricks-<model>`` spelling, so usage on such a model reported tokens with a
null cost and counted as no spend."""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.live_server import HarnessCredentials, start_live_server, terminate_process
from tests._helpers.model_catalog import offline_catalog_isolated, seed_offline_catalog

pytestmark = offline_catalog_isolated

_OWNER_EMAIL = "system-ai-cost-owner@e2e.test"
_AGENT_NAME = "e2e-system-ai-model-cost"

# The catalog lists this model only under its ``system.ai.`` key, and codex
# sessions on a Databricks gateway record usage under the same id.
_SYSTEM_AI_MODEL_ID = "system.ai.gpt-6-2-astra"
# A model the catalog lists under its ``databricks-`` key, as a control.
_DATABRICKS_MODEL_ID = "databricks-gpt-6-astra"
_SYSTEM_AI_MODEL_ROUTE = "system.ai.gpt-6-astra"
_PRICING: dict[str, float] = {
    "input_per_million_tokens": 8.0,
    "output_per_million_tokens": 40.0,
    "cache_read_per_million_tokens": 0.4,
    "cache_write_per_million_tokens": 10.0,
}
_CATALOG_ENTRY: dict[str, Any] = {
    "mode": "chat",
    "context_window": {"max_input": 922_000, "max_output": 128_000},
    "capabilities": {"function_calling": True},
    "pricing": _PRICING,
}
_INPUT_TOKENS = 40_000
_OUTPUT_TOKENS = 5_000
_CACHE_READ_TOKENS = 10_000
# Native usage counts cache reads inside the input total; they price at the cache rate.
_EXPECTED_COST_USD = (
    (_INPUT_TOKENS - _CACHE_READ_TOKENS) * _PRICING["input_per_million_tokens"]
    + _OUTPUT_TOKENS * _PRICING["output_per_million_tokens"]
    + _CACHE_READ_TOKENS * _PRICING["cache_read_per_million_tokens"]
) / 1_000_000


def _build_minimal_agent_bundle() -> bytes:
    """Build a minimal agent bundle as an in-memory tar.gz for session create."""
    config = yaml.dump(
        {
            "spec_version": 1,
            "name": _AGENT_NAME,
            "executor": {"type": "omnigent", "config": {"harness": "openai-agents"}},
            "llm": {"model": _AGENT_NAME, "connection": {"api_key": "test-key"}},
        }
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(config)
        tf.addfile(info, io.BytesIO(config))
    return buf.getvalue()


@pytest.fixture(scope="module")
def databricks_catalog_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A bare live server (no runner) pricing from an offline Databricks catalog."""
    root = tmp_path_factory.mktemp("system_ai_cost")
    server_env = seed_offline_catalog(
        root / "cache",
        "databricks",
        {_SYSTEM_AI_MODEL_ID: _CATALOG_ENTRY, _DATABRICKS_MODEL_ID: _CATALOG_ENTRY},
    )
    proc, base_url = start_live_server(
        creds=HarnessCredentials(harness="openai-agents", profile=None, llm_api_key="test-key"),
        db_path=root / "e2e.db",
        artifact_dir=root / "artifacts",
        log_path=root / "server.log",
        extra_env=server_env,
    )
    try:
        yield base_url
    finally:
        terminate_process(proc)


def _create_session(client: httpx.Client) -> str:
    """Create a real session owned by ``_OWNER_EMAIL`` and return its id."""
    resp = client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", _build_minimal_agent_bundle(), "application/gzip")},
        headers={"X-Forwarded-Email": _OWNER_EMAIL},
    )
    assert resp.status_code == 201, f"session create failed: {resp.status_code} {resp.text}"
    return resp.json()["session_id"]


def _post_native_usage(client: httpx.Client, session_id: str, *, model: str) -> None:
    """POST the ``external_session_usage`` frame a native forwarder sends (tokens, no cost)."""
    resp = client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_usage",
            "data": {
                "model": model,
                "cumulative_input_tokens": _INPUT_TOKENS,
                "cumulative_output_tokens": _OUTPUT_TOKENS,
                "cumulative_cache_read_input_tokens": _CACHE_READ_TOKENS,
            },
        },
        headers={"X-Forwarded-Email": _OWNER_EMAIL},
    )
    assert resp.status_code == 202, resp.text


def _session_cost(client: httpx.Client, session_id: str) -> tuple[Any, dict[str, Any]]:
    """Read the session's ``total_cost_usd`` and per-model usage over the REST surface."""
    resp = client.get(
        f"/v1/sessions/{session_id}",
        params={"include_items": "false", "include_liveness": "false"},
        headers={"X-Forwarded-Email": _OWNER_EMAIL},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["usage_included"] is True
    return body["total_cost_usd"], body["usage_by_model"] or {}


def test_system_ai_model_listed_under_its_own_catalog_key_is_priced(
    databricks_catalog_server: str,
) -> None:
    """Usage on ``system.ai.gpt-6-2-astra`` prices at its catalog rate, not as no cost."""
    with httpx.Client(base_url=databricks_catalog_server, timeout=30) as client:
        # Control: a ``system.ai.`` route to a ``databricks-``-keyed entry prices,
        # so a null below is the lookup, not a catalog that failed to load.
        control_id = _create_session(client)
        _post_native_usage(client, control_id, model=_SYSTEM_AI_MODEL_ROUTE)
        control_cost, _ = _session_cost(client, control_id)
        assert control_cost == pytest.approx(_EXPECTED_COST_USD), (
            "catalog precondition failed: "
            f"{_SYSTEM_AI_MODEL_ROUTE!r} priced at {control_cost!r} -- the offline catalog "
            "did not load"
        )

        session_id = _create_session(client)
        _post_native_usage(client, session_id, model=_SYSTEM_AI_MODEL_ID)
        cost, buckets = _session_cost(client, session_id)
        assert sum(int(b.get("total_tokens", 0)) for b in buckets.values()) > 0, (
            f"token usage was not recorded: {buckets!r}"
        )
        assert cost == pytest.approx(_EXPECTED_COST_USD), (
            f"usage on {_SYSTEM_AI_MODEL_ID!r} recorded tokens but total_cost_usd={cost!r}; "
            f"the catalog lists that exact id at a price that comes to {_EXPECTED_COST_USD}"
        )
