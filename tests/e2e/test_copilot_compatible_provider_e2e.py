"""A Copilot agent routed to a compatible provider answers through that endpoint.

The spawn env comes from a ``gateway`` provider in the config, the harness wrap
builds the executor from it, and the real Copilot SDK and its bundled CLI send
the turn to the repo's mock model server. No GitHub token is set.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest
import yaml

from omnigent.inner import copilot_harness
from omnigent.inner.executor import TurnComplete
from omnigent.runtime.workflow import _build_copilot_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec, LLMConfig, ProviderAuth
from tests._helpers.providers import isolate_provider_resolution
from tests.e2e.conftest import get_mock_requests, set_fallback_mock_llm

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("copilot") is None, reason="github-copilot-sdk is not installed"
)

_MODEL = "copilot-provider-e2e-model"
_REPLY = "COPILOT_PROVIDER_E2E_OK"


@pytest.mark.parametrize("wire_api", ["chat", "responses"])
async def test_copilot_answers_through_a_compatible_provider(
    isolated_mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wire_api: str,
) -> None:
    config_home = isolate_provider_resolution(monkeypatch, tmp_path / "config")
    (config_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "local-gateway": {
                        "kind": "gateway",
                        "openai": {
                            "base_url": f"{isolated_mock_llm_server_url}/v1",
                            "api_key_ref": "env:LOCAL_GATEWAY_KEY",
                            "wire_api": wire_api,
                        },
                    }
                }
            }
        )
    )
    monkeypatch.setenv("LOCAL_GATEWAY_KEY", "mock-key")
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    set_fallback_mock_llm(isolated_mock_llm_server_url, key=_MODEL, text=_REPLY)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    spec = AgentSpec(
        spec_version=1,
        name="copilot-provider-e2e",
        instructions="Answer briefly.",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "copilot", "model": _MODEL},
            model=_MODEL,
            auth=ProviderAuth(name="local-gateway"),
        ),
        llm=LLMConfig(model=_MODEL),
    )
    env = _build_copilot_spawn_env(spec, cwd=workspace)
    monkeypatch.setattr(os, "environ", {**os.environ, **env})
    executor = copilot_harness._build_copilot_executor()

    try:
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "Say the marker.", "session_id": "e2e"}], [], "SYS"
            )
        ]
    finally:
        await executor.close()

    [turn] = [event for event in events if isinstance(event, TurnComplete)]
    assert turn.response is not None and _REPLY in turn.response, events
    requests = get_mock_requests(isolated_mock_llm_server_url, key=_MODEL)
    # Chat Completions carries ``messages``; Responses carries ``input``.
    assert requests and all(("messages" in body) is (wire_api == "chat") for body in requests)
