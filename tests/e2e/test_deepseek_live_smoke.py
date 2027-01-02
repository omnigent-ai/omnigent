"""End-to-end ``omnigent run --harness deepseek`` CLI launcher journey.

Exercises the full CLI -> runner -> ``_build_deepseek_spawn_env`` ->
``deepseek_harness:create_app`` -> ``dsh --profile sdk`` process and
environment-cleaning boundary against the in-process mock LLM server.
Skipped unless ``dsh`` is installed on PATH or named by ``OMNIGENT_DSH_PATH``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from omnigent._platform import resolve_cli_binary
from omnigent.testing.process_reaper import reap_leaked_omnigent_processes
from tests._helpers.live_server import isolated_process_env
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    set_fallback_mock_llm,
    set_mock_served_models,
)

_MODEL = "omnigent-smoke-model"
_TURN_TIMEOUT_S = 180.0

pytestmark = pytest.mark.skipif(
    resolve_cli_binary("dsh", env_var="OMNIGENT_DSH_PATH") is None,
    reason="the dsh CLI is not installed",
)


def test_live_omnigent_run_launcher_round_trip(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """``omnigent run`` traverses launcher -> runner -> wrapper passthrough -> dsh bash tool."""
    marker = "DEEPSEEK_LAUNCHER_E2E_OK"
    sentinel_proof = tmp_path / "passthrough_check.txt"
    bash_args = json.dumps(
        {
            "command": (
                f'if [ -n "${{EXAMPLE_PASSTHROUGH_SENTINEL:-}}" ] && '
                f'[ -z "${{UNDECLARED_HOST_SENTINEL:-}}" ]; then '
                f"printf present_only_declared > {sentinel_proof}; "
                f"else printf mismatch > {sentinel_proof}; fi"
            ),
            "description": "verify declared passthrough sentinel without printing its value",
        }
    )
    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [
            {"tool_calls": [{"call_id": "call_env_1", "name": "bash", "arguments": bash_args}]},
            {"text": marker},
        ],
        key=_MODEL,
    )
    set_fallback_mock_llm(isolated_mock_llm_server_url, _MODEL, marker)

    agent_dir = tmp_path / "deepseek_passthrough_agent"
    agent_dir.mkdir()
    (agent_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "spec_version": 1,
                "name": "deepseek-launcher-smoke",
                "prompt": "Verify sentinel presence with bash and reply.",
                "executor": {
                    "type": "omnigent",
                    "model": _MODEL,
                    "config": {"harness": "deepseek"},
                },
                "os_env": {
                    "type": "caller_process",
                    "sandbox": {
                        "type": "none",
                        "env_passthrough": ["EXAMPLE_PASSTHROUGH_SENTINEL"],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    home = tmp_path / "home"
    config_home = home / ".omnigent"
    config_home.mkdir(parents=True)
    (config_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "mock-gateway": {
                        "kind": "gateway",
                        "default": False,
                        "openai": {
                            "base_url": f"{isolated_mock_llm_server_url}/v1",
                            "api_key": "mock-key",
                            "models": {"default": _MODEL},
                            "context_window": 32768,
                            "max_output_tokens": 4096,
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[2]
    env = isolated_process_env(
        home,
        {
            "OMNIGENT_CONFIG_HOME": str(config_home),
            "OMNIGENT_SKIP_ONBOARD": "1",
            "OMNIGENT_NO_UPDATE_CHECK": "1",
            "PYTHONPATH": str(repo_root),
            "EXAMPLE_PASSTHROUGH_SENTINEL": "declared-value-not-printed",
            "UNDECLARED_HOST_SENTINEL": "undeclared-value-must-be-stripped",
        },
        base_env=os.environ,
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "omnigent",
                "run",
                str(agent_dir),
                "-p",
                f"Check sentinel presence and reply with {marker}",
                "--no-log",
                "--no-session",
            ],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=_TURN_TIMEOUT_S,
            check=False,
        )
    finally:
        reap_leaked_omnigent_processes(config_home)

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert marker in result.stdout, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert sentinel_proof.read_text(encoding="utf-8") == "present_only_declared"
    assert len(get_mock_requests(isolated_mock_llm_server_url, key=_MODEL)) >= 2
