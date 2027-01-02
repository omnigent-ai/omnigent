"""Headless Pi requests the output-token cap configured on its routed provider."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e._harness_probes import skip_if_harness_cli_missing
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    poll_session_until_terminal,
    reset_mock_llm,
    send_user_message_to_session,
)

_MODEL = "deepseek-v4-pro:cloud"
_MAX_OUTPUT_TOKENS = 65_536
_CONTEXT_WINDOW = 262_144
_PROMPT = "Write a 320-line JSONL file named scores.jsonl in a single write call."


@pytest.mark.timeout(300)
def test_pi_requests_provider_configured_max_output_tokens(
    mock_llm_server_url: str, tmp_path: Path
) -> None:
    skip_if_harness_cli_missing("pi")
    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(mock_llm_server_url, [{"text": "Wrote scores.jsonl."}], key=_MODEL)
    with (
        server_runner(tmp_path / "stack") as stack,
        httpx.Client(base_url=stack.base_url, timeout=30, trust_env=False) as client,
    ):
        config_home = stack.runner_home / ".omnigent-config"
        config_home.mkdir(parents=True)
        provider = {
            "kind": "key",
            "default": True,
            "openai": {
                "base_url": f"{mock_llm_server_url}/v1",
                "api_key": "placeholder-key",
                "wire_api": "responses",
                "max_output_tokens": _MAX_OUTPUT_TOKENS,
                "context_window": _CONTEXT_WINDOW,
                "models": {"default": _MODEL},
            },
        }
        (config_home / "config.yaml").write_text(
            yaml.safe_dump({"auth": {"type": "api_key"}, "providers": {"local-llm": provider}})
        )
        stack.start_runner(
            env={
                "OMNIGENT_CONFIG_HOME": str(config_home),
                "OPENAI_API_KEY": None,
                "OPENAI_BASE_URL": None,
                "PI_CODING_AGENT_DIR": None,
            }
        )
        spec = {
            "spec_version": 1,
            "name": "pi-output-limit",
            "prompt": "You are a coding assistant.",
            "executor": {"model": _MODEL, "config": {"harness": "pi"}},
            "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
        }
        response = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
        )
        response.raise_for_status()
        session_id = response.json()["session_id"]
        bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id, timeout=180)

        response_id = send_user_message_to_session(client, session_id=session_id, content=_PROMPT)
        result = poll_session_until_terminal(
            client, session_id=session_id, response_id=response_id, timeout=180
        )

    turn_requests = [
        body
        for body in get_mock_requests(mock_llm_server_url, key=_MODEL)
        if _PROMPT in json.dumps(body.get("input"))
    ]
    assert turn_requests, "pi sent no model request for the turn"
    assert turn_requests[0].get("max_output_tokens") == _MAX_OUTPUT_TOKENS
    assert result["status"] == "completed", result
