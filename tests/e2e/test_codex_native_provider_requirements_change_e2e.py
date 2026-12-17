"""A live native Codex session answers the next message after a managed requirements change.

Real server, runner, Codex and tmux processes run against local mock providers.
Each Codex process sees a test-owned ``/etc/codex/requirements.toml`` through a
bwrap bind, so the test edits the managed requirements between two messages.
The assertions are the transcript outcome only, so the test runs unchanged on
any branch.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent._wrapper_labels import (
    CODEX_NATIVE_WRAPPER_VALUE,
    UI_MODE_LABEL_KEY,
    UI_MODE_TERMINAL_VALUE,
    WRAPPER_LABEL_KEY,
)
from omnigent.harnesses.codex_native.bridge import read_bridge_state
from omnigent.harnesses.codex_native.main import _materialize_codex_agent_spec
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import configure_mock_llm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4-mini"
_MINIMUM_CODEX_VERSION = (0, 166, 0)
_REPLY_TIMEOUT_S = 120


def _codex_version(codex: str) -> tuple[int, ...] | None:
    """Return the ``major.minor.patch`` tuple that ``codex --version`` prints."""
    output = subprocess.run(
        [codex, "--version"], capture_output=True, text=True, timeout=60, check=False
    ).stdout
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", output)
    return tuple(int(part) for part in match.groups()) if match else None


def _write_codex_shim(shim_dir: Path, bwrap: str, real_codex: str, etc_codex_dir: Path) -> Path:
    """Write a ``codex`` script that runs the real binary with *etc_codex_dir* over /etc/codex."""
    shim = shim_dir / "codex"
    shim.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(bwrap)} --dev-bind / / "
        f"--bind {shlex.quote(str(etc_codex_dir))} /etc/codex "
        f'{shlex.quote(real_codex)} "$@"\n'
    )
    shim.chmod(0o755)
    return shim


def _isolation_unavailable(bwrap: str, shim: Path, probe_dir: Path) -> str | None:
    """Return why the shim cannot isolate /etc/codex on this host, or ``None``."""
    probe_dir.mkdir()
    (probe_dir / "probe-marker").write_text("ok")
    bind = subprocess.run(
        [
            bwrap,
            "--dev-bind",
            "/",
            "/",
            "--bind",
            str(probe_dir),
            "/etc/codex",
            "/bin/sh",
            "-c",
            "test -f /etc/codex/probe-marker",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if bind.returncode != 0:
        return f"bwrap cannot bind over /etc/codex: {bind.stderr.strip()[-300:]}"
    version = subprocess.run(
        [str(shim), "--version"], capture_output=True, text=True, timeout=120, check=False
    )
    if version.returncode != 0:
        return f"codex under the requirements shim failed: {version.stderr.strip()[-300:]}"
    return None


def _model_provider_table(name: str, base_url: str) -> str:
    """Return a loopback Responses provider table, used for both config and requirements."""
    return "\n".join(
        [
            f"[model_providers.{name}]",
            f'name = "{name}"',
            f'base_url = "{base_url}/v1"',
            'wire_api = "responses"',
            "requires_openai_auth = false",
            f"[model_providers.{name}.auth]",
            'command = "printf"',
            'args = ["mock-key"]',
            "",
        ]
    )


def _bridge_state_for(state_root: Path, session_id: str):
    """Return the native bridge state published for *session_id*, if any."""
    for path in state_root.glob("*/state.json"):
        value = read_bridge_state(path.parent)
        if value is not None and value.session_id == session_id:
            return value
    return None


@pytest.mark.posix_only
@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    "shape",
    ["same-provider-definition-changed", "required-provider-changed"],
)
def test_native_codex_next_message_is_answered_after_requirements_change(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    mock_llm_server_url: str,
    shape: str,
) -> None:
    """A message sent after a managed provider requirement changes gets a reply."""
    real_codex = shutil.which("codex")
    if real_codex is None or shutil.which("tmux") is None:
        pytest.skip("requires real Codex and tmux binaries")
    version = _codex_version(real_codex)
    if version is None or version < _MINIMUM_CODEX_VERSION:
        found = ".".join(map(str, version)) if version else "unknown"
        minimum = ".".join(map(str, _MINIMUM_CODEX_VERSION))
        pytest.skip(f"requires Codex >= {minimum} for requirements.toml; found {found}")
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        pytest.skip("requires bwrap to isolate the test's /etc/codex/requirements.toml")

    shim_dir = tmp_path / "codex-shim"
    shim_dir.mkdir()
    etc_codex_dir = tmp_path / "etc-codex"
    etc_codex_dir.mkdir()
    requirements_path = etc_codex_dir / "requirements.toml"
    shim = _write_codex_shim(shim_dir, bwrap, real_codex, etc_codex_dir)
    unavailable = _isolation_unavailable(bwrap, shim, tmp_path / "bwrap-probe")
    if unavailable is not None:
        pytest.skip(unavailable)

    providers = {"legacy": isolated_mock_llm_server_url, "managed": mock_llm_server_url}
    thread_provider = "managed" if shape == "same-provider-definition-changed" else "legacy"
    managed_table = _model_provider_table("managed", mock_llm_server_url)
    if shape == "same-provider-definition-changed":
        requirements_initial = f'model_provider = "managed"\n{managed_table}'
        requirements_changed = (
            f'model_provider = "managed"\n{managed_table}'
            '[model_providers.managed.http_headers]\nX-Policy-Revision = "2"\n'
        )
    else:
        requirements_initial = ""
        requirements_changed = f'model_provider = "managed"\n{managed_table}'
    requirements_path.write_text(requirements_initial)

    source_home = tmp_path / "codex-config"
    source_home.mkdir()
    (source_home / "config.toml").write_text(
        "\n".join(
            [
                f'model_provider = "{thread_provider}"',
                f'model = "{_MODEL}"',
                "analytics.enabled = false",
                "feedback.enabled = false",
                "features.plugins = false",
                'otel.metrics_exporter = "none"',
                "check_for_update_on_startup = false",
                *(_model_provider_table(name, url) for name, url in providers.items()),
            ]
        )
    )

    config_root = tmp_path / "config"
    config_root.mkdir()
    (config_root / "config.yaml").write_text(
        json.dumps(
            {
                "runner": {"idle_timeout_s": 0},
                "providers": {
                    name: {
                        "kind": "cli-config",
                        "cli": "codex",
                        "model_provider": name,
                        "default": name == thread_provider,
                    }
                    for name in providers
                },
            }
        )
    )
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    base_env["PATH"] = os.pathsep.join([str(shim_dir), os.environ.get("PATH", "")])
    native_env = {
        "OMNIGENT_CONFIG_HOME": str(config_root),
        "CODEX_HOME": str(source_home),
    }

    def answer_with(prompt: str, reply: str) -> None:
        """Serve *reply* for any request carrying *prompt*, on every mock provider."""
        for url in providers.values():
            configure_mock_llm(url, [], match=prompt)
            httpx.post(
                f"{url}/mock/set_fallback",
                json={"key": prompt, "text": reply},
                timeout=5,
            ).raise_for_status()

    with (
        server_runner(
            tmp_path / "stack",
            base_env=base_env,
            server_cwd=_REPO_ROOT,
            server_env=native_env,
            poll_interval=0.1,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            trust_env=False,
            timeout=60,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        state_root = stack.runner_home / ".omnigent" / "codex-native"
        stack.start_runner(env=native_env, cwd=_REPO_ROOT)
        spec = yaml.safe_load(_materialize_codex_agent_spec(tmp_path, model=_MODEL).read_text())
        create = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"codex-native-ui.yaml": yaml.safe_dump(spec).encode()}),
            metadata={
                "workspace": str(stack.workspace),
                "terminal_launch_args": ["-s", "read-only", "-a", "never"],
                "labels": {
                    WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE,
                    UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE,
                },
            },
        )
        create.raise_for_status()
        session_id = create.json()["session_id"]
        client.patch(
            f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
        ).raise_for_status()
        terminal = client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
        )
        assert terminal.is_success, f"{terminal.text}\n{stack.log_tail()}"

        def bridge_state():
            return _bridge_state_for(state_root, session_id)

        def transcript_after(prompt: str) -> list[dict]:
            """Return the items from the user message carrying *prompt* to the end."""
            response = client.get(
                f"/v1/sessions/{session_id}/items",
                params={"limit": 100, "order": "asc"},
            )
            response.raise_for_status()
            items = response.json().get("data", [])
            starts = [index for index, item in enumerate(items) if prompt in json.dumps(item)]
            return items[starts[-1] :] if starts else []

        def assert_answered(prompt: str, reply: str) -> None:
            """Wait for *reply* after *prompt*; fail at once on any error item after it."""
            deadline = time.monotonic() + _REPLY_TIMEOUT_S
            while True:
                tail = transcript_after(prompt)
                errors = [item for item in tail if item.get("type") == "error"]
                assert not errors, (
                    f"message {prompt!r} recorded an error item: {json.dumps(errors)[:3000]}"
                )
                if any(reply in json.dumps(item) for item in tail):
                    status = client.get(f"/v1/sessions/{session_id}").json().get("status")
                    assert status != "failed", f"session failed after {prompt!r}: {status}"
                    return
                if time.monotonic() >= deadline:
                    raise AssertionError(
                        f"no reply {reply!r} to {prompt!r} within {_REPLY_TIMEOUT_S}s; "
                        f"transcript after the message: {json.dumps(tail)[-3000:]}\n"
                        f"{stack.log_tail()}"
                    )
                time.sleep(0.5)

        poll_until(lambda: bridge_state() is not None, timeout_s=120, interval_s=0.5)
        first_prompt = f"requirements-probe-{uuid.uuid4().hex}"
        first_reply = f"first-reply-{uuid.uuid4().hex}"
        answer_with(first_prompt, first_reply)
        send_user_text(client, session_id=session_id, text=first_prompt)
        assert_answered(first_prompt, first_reply)
        poll_until(
            lambda: (state := bridge_state()) is not None and state.active_turn_id is None,
            timeout_s=60,
            interval_s=0.5,
        )

        requirements_path.write_text(requirements_changed)
        second_prompt = f"requirements-changed-{uuid.uuid4().hex}"
        second_reply = f"second-reply-{uuid.uuid4().hex}"
        answer_with(second_prompt, second_reply)
        send_user_text(client, session_id=session_id, text=second_prompt)
        assert_answered(second_prompt, second_reply)
