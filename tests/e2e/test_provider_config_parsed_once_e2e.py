"""E2E: the server parses the global config.yaml once per change, not on every turn.

Each turn and each MCP tool call builds the session's policy engine, and each
turn also updates the session's usage. Both read the user's global
``config.yaml`` for its providers, so the server used to open and YAML-parse
that file two or three times per request, in worker threads, holding the GIL
for 1-2 ms each time with an ordinary 1 KB config. That is redundant work on
every turn, not a stall at realistic sizes.

The server, runner, MCP proxy and model client are real; the model endpoint is
the e2e mock. A bootstrap counts every parse of the server's ``config.yaml``.
After a warm-up, the test runs 5 turns and 20 MCP tool calls (8 of them at
once): the server may parse the file at most once. Then it rewrites the file,
as ``omni setup`` does, and after the write settles makes 3 more tool calls:
the server must re-parse it exactly once, so the edit takes effect.

Run:
    uv run --no-sync pytest tests/e2e/test_provider_config_parsed_once_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

_REPO = Path(__file__).resolve().parents[2]
_MCP_FIXTURE = _REPO / "tests" / "tools" / "fixtures" / "env_probe_stdio_mcp_server.py"
# Installed before the CLI starts: counts each parse of the global config.yaml.
_COUNT_CONFIG_PARSES_BOOTSTRAP = """
import os
import time

import yaml

_HITS_FILE = os.environ["E2E_CONFIG_PARSES_FILE"]
_parse = yaml.safe_load


def _counted(stream):
    name = getattr(stream, "name", "")
    if isinstance(name, str) and name.endswith(os.path.join(".omnigent", "config.yaml")):
        with open(_HITS_FILE, "a") as hits:
            hits.write(f"{time.time()}\\n")
    return _parse(stream)


yaml.safe_load = _counted

from omnigent.cli import main

main()
"""
# An ordinary global config: two gateway providers with model families.
_CONFIG = {
    "providers": {
        "company-gateway": {
            "kind": "gateway",
            "openai": {
                "base_url": "https://gateway.example.com/serving-endpoints/openai/v1",
                "wire_api": "responses",
                "api_key": "sk-test-not-a-real-key",
                "models": {"default": "gpt-5.1", "fast": "gpt-5.1-mini"},
            },
            "anthropic": {
                "base_url": "https://gateway.example.com/serving-endpoints/anthropic",
                "api_key": "sk-ant-test-not-a-real-key",
                "models": {"default": "claude-sonnet-4-5", "fast": "claude-haiku-4-5"},
            },
        },
        "openrouter": {
            "kind": "gateway",
            "openai": {
                "base_url": "https://openrouter.example.com/api/v1",
                "api_key": "sk-or-test-not-a-real-key",
                "models": {"default": "openai/gpt-5.1"},
            },
        },
    },
    "inference": {"default_provider": "company-gateway"},
}
_MODEL = "config-cache-model"
# The loader re-reads a file written within this long; wait it out after a write.
_SETTLE_S = 1.5


def _parses_since(hits: Path, since: float) -> int:
    """Count config.yaml parses the server recorded at or after *since*."""
    if not hits.exists():
        return 0
    return sum(1 for line in hits.read_text().splitlines() if line and float(line) >= since)


@pytest.mark.min_server_version("0.26.0")
def test_turns_and_tool_calls_parse_the_global_config_once(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    hits = tmp_path / "config-parses"
    runner_tmp = tempfile.mkdtemp(prefix="cfg-once-", dir="/tmp")
    set_fallback_mock_llm(isolated_mock_llm_server_url, _MODEL, "Done.")
    try:
        with (
            server_runner(
                tmp_path / "stack",
                server_bootstrap=_COUNT_CONFIG_PARSES_BOOTSTRAP,
                server_env={"E2E_CONFIG_PARSES_FILE": str(hits)},
                server_cwd=_REPO,
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            config_path = stack.server_home / ".omnigent" / "config.yaml"
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(yaml.safe_dump(_CONFIG))
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            spec = {
                "spec_version": 1,
                "name": f"config-once-{uuid.uuid4().hex[:6]}",
                "prompt": "Answer the user.",
                "executor": {
                    "type": "omnigent",
                    "model": _MODEL,
                    "config": {"harness": "openai-agents"},
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": f"{isolated_mock_llm_server_url}/v1",
                    },
                },
                "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
                "tools": {
                    "probe": {
                        "type": "mcp",
                        "command": sys.executable,
                        "args": [str(_MCP_FIXTURE)],
                    }
                },
            }
            internal = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
                headers=internal,
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]
            bind_session_runner(client.patch, "", session_id, stack.runner_id)
            mcp_url = f"/v1/sessions/{session_id}/mcp"
            # A tool call with no policy builds no engine and reads no config, so attach a
            # permissive session policy: every call then builds the engine, as a governed
            # session does, and the rewrite below must still be re-read exactly once.
            attached = client.post(
                f"/v1/sessions/{session_id}/policies",
                headers=internal,
                json={
                    "name": "permissive",
                    "type": "python",
                    "handler": "omnigent.policies.builtins.safety.max_tool_calls_per_session",
                    "factory_params": {"limit": 1000},
                },
            )
            attached.raise_for_status()

            def tool_call(http: httpx.Client) -> dict:
                body = {
                    "jsonrpc": "2.0",
                    "id": uuid.uuid4().hex[:8],
                    "method": "tools/call",
                    "params": {"name": "probe__read_env", "arguments": {"name": "HOME"}},
                }
                response = http.post(mcp_url, json=body, headers=internal)
                response.raise_for_status()
                return response.json()

            def turn(text: str) -> dict:
                response_id = send_user_message_to_session(
                    client, session_id=session_id, content=text
                )
                return poll_session_until_terminal(
                    client, session_id=session_id, response_id=response_id, timeout=120
                )

            # Warm up: the first turn and tool call parse the file and start the MCP server.
            turn("warm up")
            tool_call(client)
            time.sleep(_SETTLE_S)

            started = time.time()
            turns = [turn(f"turn {i}") for i in range(5)]
            calls = [tool_call(client) for _ in range(12)]
            with ThreadPoolExecutor(8) as pool:

                def own_client_call(_: int) -> dict:
                    with httpx.Client(
                        base_url=stack.base_url, trust_env=False, timeout=120.0
                    ) as own:
                        return tool_call(own)

                calls += list(pool.map(own_client_call, range(8)))
            burst_parses = _parses_since(hits, started)

            # A writer replaces the file (omni setup writes a new file and renames it over).
            edited = {**_CONFIG, "inference": {"default_provider": "openrouter"}}
            staged = config_path.with_name("config.yaml.tmp")
            staged.write_text(yaml.safe_dump(edited))
            os.replace(staged, config_path)
            time.sleep(_SETTLE_S)
            rewritten = time.time()
            calls += [tool_call(client) for _ in range(3)]
            rewrite_parses = _parses_since(hits, rewritten)
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    print(json.dumps({"burst_parses": burst_parses, "rewrite_parses": rewrite_parses}))
    # Positive evidence: every turn finished and every tool call returned its result.
    assert all(t.get("status") == "completed" for t in turns), [t.get("status") for t in turns]
    assert all("result" in c and not c["result"].get("isError") for c in calls), calls[:2]
    assert burst_parses <= 1, (
        f"the server parsed config.yaml {burst_parses} times across 5 turns and 20 MCP tool "
        "calls (expected at most 1: the file didn't change)"
    )
    assert rewrite_parses == 1, (
        f"the server parsed config.yaml {rewrite_parses} times across 3 tool calls after it "
        "was rewritten (expected exactly 1: the edit, read once)"
    )
