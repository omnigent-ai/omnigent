"""A real host launches the selected Claude wrapper without a bare Claude CLI."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from omnigent.host.session_env import session_env_handoff
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.timeout(180),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux"),
]


@pytest.mark.parametrize("launch_context", ["configured", "forwarded-home", "nested-env"])
def test_host_launches_selected_claude_command_without_bare_cli(
    tmp_path: Path, launch_context: str
) -> None:
    checkout = Path(__file__).resolve().parents[2]
    marker = tmp_path / "launcher.json"
    launcher = tmp_path / "selected-launcher"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "import omnigent\n"
        "if '--version' in sys.argv:\n"
        "    print('2.1.333 (Claude Code)')\n"
        "    raise SystemExit(0)\n"
        "if '-p' in sys.argv or '--print' in sys.argv:\n"
        "    print('{}')\n"
        "    raise SystemExit(0)\n"
        f"Path({str(marker)!r}).write_text(json.dumps({{\n"
        "    'launcher': __file__, 'cwd': os.getcwd(), 'home': os.environ['HOME'],\n"
        "    'framework_source': omnigent.__file__\n"
        "}))\n"
        "print('selected launcher started', flush=True)\n"
        "print('─' * 30 + '\\n❯ \\n' + '─' * 30, flush=True)\n"
        "while True:\n"
        "    time.sleep(0.2)\n"
    )
    launcher.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # The daemon and zygote import before a session forwards its HOME.
    origin_check = (
        "from pathlib import Path\nimport omnigent\n"
        f"assert Path(omnigent.__file__).resolve().is_relative_to(Path({str(checkout)!r}))\n"
    )
    server_bootstrap = origin_check + "from omnigent.cli import main\nmain()\n"
    host_bootstrap = (
        "import os\nos.environ.pop('OMNIGENT_CONFIG_HOME', None)\n"
        + origin_check
        + "from omnigent.host._daemon_entry import main\nmain()\n"
    )
    command = str(launcher)
    args: list[str] = []
    if launch_context == "nested-env":
        command = "/usr/bin/env"
        args = ["/usr/bin/env", str(launcher)]
    host_config = {"harness": {"claude-native": {"command": command, "args": args}}}
    runner_home = tmp_path / "runner-home"
    if launch_context == "forwarded-home":
        config_dir = runner_home / ".omnigent"
        config_dir.mkdir(parents=True)
        (config_dir / "config.yaml").write_text(json.dumps(host_config))
        host_config = {
            "harness": {"claude-native": {"command": str(tmp_path / "host-only-missing")}}
        }
    source_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OMNIGENT", "HARNESS_", "RUNNER_"))
    }
    source_env["PYTHONPATH"] = os.pathsep.join(
        str(checkout / directory) for directory in (".", "sdks/python-client", "sdks/ui")
    )
    runtime_env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "SHELL": "/bin/sh",
        "OMNIGENT_SKIP_WEB_UI": "1",
        "OMNIGENT_WRAPPER_COMMAND": None,
        "OMNIGENT_REQUIRE_WRAPPER": None,
    }
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=server_bootstrap,
            base_env=source_env,
            env=runtime_env,
            cwd=checkout,
        ) as base_url,
        isolated_host(
            tmp_path / "host",
            base_url,
            config=host_config,
            base_env=source_env,
            env=runtime_env,
            command=[sys.executable, "-c", host_bootstrap, "--server", base_url],
            cwd=checkout,
        ) as host,
        httpx.Client(
            base_url=base_url,
            trust_env=False,
            timeout=120,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        host.wait_online(client, timeout=45)
        created = create_native_session(
            client, base_url, harness="claude", metadata={"workspace": str(workspace)}
        )
        session_id = str(created["session_id"])
        forwarded = {"HOME": str(runner_home)} if launch_context == "forwarded-home" else {}
        with (
            patch.dict(os.environ, {"OMNIGENT_DATA_DIR": str(host.home / ".omnigent")}),
            session_env_handoff(session_id, forwarded) as handoff,
        ):
            body = {"session_id": session_id, "workspace": str(workspace)}
            if handoff is not None:
                body["session_env_handoff_id"] = handoff
            launched = client.post(f"/v1/hosts/{host.host_id}/runners", json=body)
        assert launched.status_code == 200, launched.text
        runner_id = launched.json()["runner_id"]
        assert runner_id
        response = client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "claude", "session_key": "main", "ensure_native_terminal": True},
        )
        assert response.status_code == 200, response.text
        poll_until(marker.exists, timeout_s=30)
        recorded = json.loads(marker.read_text())
        assert recorded["launcher"] == str(launcher)
        assert recorded["cwd"] == str(workspace)
        expected_home = runner_home if launch_context == "forwarded-home" else host.home
        assert recorded["home"] == str(expected_home)
        assert Path(recorded["framework_source"]).resolve().is_relative_to(checkout)
        if launch_context == "forwarded-home":
            assert "Forked runner via zygote" in host.log_path.read_text(errors="replace")
