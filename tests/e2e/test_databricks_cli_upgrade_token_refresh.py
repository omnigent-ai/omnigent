r"""Exercise prompt-gate token recovery after Databricks CLI login changes.

The journeys use a real server, runner auth factory, tool relay, and
``UserPromptSubmit`` hook process. One long-lived factory spans each CLI change.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.native.native_policy_hook import _EVALUATE_POLICY_RETRY_BUDGET_S
from tests._helpers.live_server import find_free_port
from tests._helpers.session import bundle_files, post_session_bundle

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Keep CI proxy settings out of loopback calls.
_http = httpx.Client(trust_env=False)

_PYTHONPATH = os.pathsep.join(
    [
        str(_REPO_ROOT),
        str(_REPO_ROOT / "sdks" / "python-client"),
        str(_REPO_ROOT / "sdks" / "ui"),
        os.environ.get("PYTHONPATH", ""),
    ]
)

_HEALTH_TIMEOUT_S = 120.0
_POLL_S = 0.5
# A hook that fails closed may first spend its whole retry budget.
_HOOK_TIMEOUT_S = _EVALUATE_POLICY_RETRY_BUDGET_S + 60.0

_EXTERNAL_SID = "11111111-2222-4333-8444-555566667777"

_TOKEN_TTL_S = 12
_EXPIRY_WAIT_S = _TOKEN_TTL_S + 6

_TOKEN_REFRESH_FAILURE = "Databricks token refresh returned no token"

_RELOGIN_STEP = "databricks auth login"
# The Databricks CLI's own error when its refresh token is rejected.
_REFRESH_TOKEN_INVALID = (
    "Error: A new access token could not be retrieved because the refresh token is invalid. "
    "To reauthenticate, run the following command:\n  $ databricks auth login --profile DEFAULT"
)


def _localhost_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a worktree subprocess environment without proxy settings."""
    env = {
        **os.environ,
        "PYTHONPATH": _PYTHONPATH,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(name, None)
    env.update(extra or {})
    return env


def _terminate(proc: subprocess.Popen[bytes] | None) -> None:
    """Stop a spawned process."""
    if proc is None or proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _wait_http_ok(url: str, deadline: float) -> None:
    """Wait for a successful health check."""
    last = "not polled"
    while time.monotonic() < deadline:
        try:
            if _http.get(url, timeout=2.0).status_code == 200:
                return
        except httpx.HTTPError as exc:
            last = repr(exc)
        time.sleep(_POLL_S)
    raise AssertionError(f"server never became healthy at {url}; last: {last}")


def _install_fake_cli(brew: Path, version: str) -> Path:
    """Install a >1MB fake CLI that emits a short-lived OAuth token."""
    bin_dir = brew / "Cellar" / "databricks" / version / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    cli = bin_dir / "databricks"
    pad = "# " + "x" * 1022 + "\n"
    script = (
        "#!/usr/bin/env python3\n"
        "import json\n"
        "from datetime import datetime, timedelta\n"
        f"expiry = datetime.now() + timedelta(seconds={_TOKEN_TTL_S})\n"
        "expiry_text = expiry.strftime('%Y-%m-%dT%H:%M:%S')\n"
        f'print(json.dumps({{"access_token": "fake-cli-token-{version}", '
        '"token_type": "Bearer", "expiry": expiry_text}))\n' + pad * 1100
    )
    cli.write_text(script)
    cli.chmod(0o755)
    return cli


def _install_switchable_cli(bin_dir: Path, mode: Path) -> None:
    """Install a >1MB fake CLI that rejects its refresh token while *mode* reads ``expired``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    cli = bin_dir / "databricks"
    pad = "# " + "x" * 1022 + "\n"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from datetime import datetime, timedelta\n"
        "from pathlib import Path\n"
        f"login = Path({str(mode)!r}).read_text().strip()\n"
        "if login == 'expired':\n"
        f"    sys.exit({_REFRESH_TOKEN_INVALID!r})\n"
        f"expiry = datetime.now() + timedelta(seconds={_TOKEN_TTL_S})\n"
        'print(json.dumps({"access_token": f"fake-cli-token-{login}", "token_type": "Bearer", '
        '"expiry": expiry.strftime("%Y-%m-%dT%H:%M:%S")}))\n' + pad * 1100
    )
    cli.chmod(0o755)


def _isolate_cli_profile(monkeypatch: pytest.MonkeyPatch, home: Path, bin_dir: Path) -> None:
    """Point the SDK at a ``databricks-cli`` profile and the CLI staged in *bin_dir*."""
    from databricks.sdk.oauth import HostMetadata

    def _offline_host_metadata(_host: str) -> HostMetadata:
        return HostMetadata(oidc_endpoint="")

    monkeypatch.setattr("databricks.sdk.config.get_host_metadata", _offline_host_metadata)
    home.mkdir(parents=True)
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = https://workspace.example.com\nauth_type = databricks-cli\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    # Isolate the staged profile from ambient and delegated credentials.
    for name in list(os.environ):
        if name.startswith(("DATABRICKS", "OMNIGENT_RUNNER")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)


def _point_stable_symlink(brew: Path, version: str) -> None:
    """Point the stable CLI symlink at a Cellar version."""
    stable = brew / "bin" / "databricks"
    stable.parent.mkdir(parents=True, exist_ok=True)
    if stable.is_symlink() or stable.exists():
        stable.unlink()
    stable.symlink_to(Path("..") / "Cellar" / "databricks" / version / "bin" / "databricks")


def _start_server(tmp_path: Path) -> tuple[subprocess.Popen[bytes], str]:
    """Start a real server on loopback."""
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    log = (tmp_path / "server.log").open("w")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from omnigent.cli import main; main()",
            "server",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--database-uri",
            f"sqlite:///{tmp_path / 'db.sqlite'}",
            "--artifact-location",
            str(tmp_path / "artifacts"),
        ],
        env=_localhost_env(),
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    _wait_http_ok(f"{base_url}/health", time.monotonic() + _HEALTH_TIMEOUT_S)
    return proc, base_url


def _create_session(base_url: str) -> str:
    """Register a minimal agent and return its session ID."""
    cfg = {
        "name": "cli-upgrade-repro",
        "prompt": "You are a test agent.",
        "executor": {"harness": "openai-agents", "model": "gpt-4o-mini"},
    }
    data = yaml.safe_dump(cfg).encode()
    bundle_bytes = bundle_files({"cli-upgrade-repro.yaml": data})
    resp = post_session_bundle(_http.post, f"{base_url}/v1/sessions", bundle_bytes, timeout=30.0)
    resp.raise_for_status()
    return str(resp.json()["session_id"])


def _run_prompt_submit_hook(
    bridge_dir: Path, prompt: str, argv: list[str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run the production ``UserPromptSubmit`` hook subprocess, or *argv* when given."""
    payload = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "session_id": _EXTERNAL_SID,
            "cwd": str(bridge_dir),
        }
    ).encode()
    return subprocess.run(
        argv
        or [
            sys.executable,
            "-m",
            "omnigent.harnesses.claude_native.hook",
            "evaluate-policy",
            "--bridge-dir",
            str(bridge_dir),
        ],
        input=payload,
        capture_output=True,
        timeout=_HOOK_TIMEOUT_S,
        env=_localhost_env(),
    )


def _installed_prompt_hook_argv(base_url: str, bridge_dir: Path) -> list[str]:
    """Return the ``UserPromptSubmit`` policy command Claude Code is launched with."""
    from omnigent.harnesses.claude_native.bridge import build_hook_settings

    settings = build_hook_settings(bridge_dir, ap_server_url=base_url)
    [command] = [
        hook["command"]
        for entry in settings["hooks"]["UserPromptSubmit"]
        for hook in entry["hooks"]
        if "evaluate-policy" in str(hook.get("command", ""))
    ]
    return ["/bin/sh", "-c", str(command)]


def test_prompt_survives_databricks_cli_upgrade_mid_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt survives a CLI upgrade under a live runner."""
    brew = tmp_path / "homebrew"
    # Stage a Homebrew-like CLI before the SDK resolves its executable path.
    _install_fake_cli(brew, "1.15.0")
    _point_stable_symlink(brew, "1.15.0")
    _isolate_cli_profile(monkeypatch, tmp_path / "home", brew / "bin")

    server_proc: subprocess.Popen[bytes] | None = None
    try:
        server_proc, base_url = _start_server(tmp_path)
        session_id = _create_session(base_url)
        with _prompt_hook_bridge(base_url, session_id, tmp_path) as (factory, bridge_dir):
            _assert_upgrade_survives(brew, base_url, factory, bridge_dir)
    finally:
        _terminate(server_proc)


@contextlib.contextmanager
def _prompt_hook_bridge(
    base_url: str, session_id: str, workspace: Path
) -> Iterator[tuple[Callable[[], str | None], Path]]:
    """Serve the session's policy relay through one long-lived runner auth factory."""
    from omnigent.cli_auth import open_server_client
    from omnigent.harnesses.claude_native.bridge import (
        prepare_bridge_dir,
        start_tool_relay,
        write_active_session_id,
    )
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    relay = None
    policy_client = None
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        factory = _make_auth_token_factory(base_url)
        assert factory is not None, (
            "runner auth factory did not resolve the databricks-cli profile"
        )
        policy_client = open_server_client(
            base_url,
            auth=_RunnerDatabricksAuth(factory, server_url=base_url),
            timeout=httpx.Timeout(5.0, read=None),
            follow_redirects=False,
        )
        bridge_dir = prepare_bridge_dir(session_id, workspace=workspace)

        async def _noop_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            del name, arguments
            return {}

        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[],
            tool_executor=_noop_tool,
            loop=loop,
            policy_client=policy_client,
            session_id=session_id,
        )
        write_active_session_id(bridge_dir, session_id)
        yield factory, bridge_dir
    finally:
        if relay is not None:
            relay.close()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)
        if policy_client is not None:
            asyncio.run(policy_client.aclose())


def _assert_upgrade_survives(
    brew: Path, base_url: str, factory: Callable[[], str | None], bridge_dir: Path
) -> None:
    """Upgrade the CLI under *factory* and require the next prompt to pass."""
    from omnigent.runner._entry import _make_auth_token_factory

    first_token = factory()
    assert first_token and "1.15.0" in first_token, (
        f"expected a token minted by the 1.15.0 CLI, got {first_token!r}"
    )
    # Verify the full policy path before changing the CLI.
    control = _run_prompt_submit_hook(bridge_dir, "hello before the upgrade")
    assert control.returncode == 0 and not control.stdout.strip(), (
        "Control leg (before the CLI upgrade) unexpectedly blocked the prompt -- the "
        "server/relay/auth chain is unhealthy, so the post-upgrade leg would prove "
        f"nothing. hook returncode={control.returncode} "
        f"stdout={control.stdout.decode()!r} "
        f"stderr={control.stderr.decode()!r}"
    )

    _install_fake_cli(brew, "1.16.1")
    _point_stable_symlink(brew, "1.16.1")
    shutil.rmtree(brew / "Cellar" / "databricks" / "1.15.0")
    assert (brew / "bin" / "databricks").resolve().is_file(), (
        "stable symlink should resolve to the upgraded binary"
    )

    # Force a refresh after removing the old versioned path.
    time.sleep(_EXPIRY_WAIT_S)

    after = _run_prompt_submit_hook(bridge_dir, "hello after the upgrade")
    # Confirm a fresh factory resolves the upgraded executable.
    fresh_factory = _make_auth_token_factory(base_url)
    fresh_token = fresh_factory() if fresh_factory is not None else None
    assert fresh_token and "1.16.1" in fresh_token, (
        f"a fresh runner should mint a token from the upgraded 1.16.1 CLI; got {fresh_token!r}"
    )

    assert after.returncode == 0 and not after.stdout.strip(), (
        "Bug reproduced: after a `brew upgrade databricks` under a live runner, the "
        "Databricks SDK re-ran the versioned CLI realpath it baked at construction -- "
        "now deleted by the upgrade -- so every token refresh 404s and the "
        f"claude-native UserPromptSubmit hook latches fail-closed ({_TOKEN_REFRESH_FAILURE}). "
        "A fresh runner resolves the current binary fine, so only the baked path broke. "
        f"hook returncode={after.returncode} stdout={after.stdout.decode()!r}\n"
        f"hook stderr={after.stderr.decode().strip()!r}"
    )


@pytest.mark.timeout(_HOOK_TIMEOUT_S + 60)
def test_expired_databricks_login_block_names_relogin_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt blocked by an unrefreshable CLI login names the re-login step, then recovers."""
    login = tmp_path / "cli-login"
    login.write_text("first")
    _install_switchable_cli(tmp_path / "bin", login)
    _isolate_cli_profile(monkeypatch, tmp_path / "home", tmp_path / "bin")

    server_proc: subprocess.Popen[bytes] | None = None
    try:
        server_proc, base_url = _start_server(tmp_path)
        session_id = _create_session(base_url)
        with _prompt_hook_bridge(base_url, session_id, tmp_path) as (_factory, bridge_dir):
            control = _run_prompt_submit_hook(bridge_dir, "hello")
            assert control.returncode == 0 and not control.stdout.strip(), (
                "control prompt was blocked while the login worked: "
                f"stdout={control.stdout.decode()!r} stderr={control.stderr.decode()!r}"
            )
            login.write_text("expired")
            time.sleep(_EXPIRY_WAIT_S)
            blocked = _run_prompt_submit_hook(bridge_dir, "try again")
            login.write_text("relogin")
            recovered = _run_prompt_submit_hook(bridge_dir, "hello after re-login")
    finally:
        _terminate(server_proc)

    decision = json.loads(blocked.stdout)
    assert decision.get("decision") == "block", f"expired login did not block: {decision!r}"
    assert recovered.returncode == 0 and not recovered.stdout.strip(), (
        "the same runner still blocked prompts after re-login: "
        f"stdout={recovered.stdout.decode()!r} stderr={recovered.stderr.decode()!r}"
    )
    assert _RELOGIN_STEP in decision["reason"], (
        f"the block does not tell the user to run `{_RELOGIN_STEP}`: {decision['reason']!r}"
    )


def test_installed_prompt_hook_block_names_relogin_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code's installed prompt hook, via the relay, names the re-login step."""
    login = tmp_path / "cli-login"
    login.write_text("first")
    _install_switchable_cli(tmp_path / "bin", login)
    _isolate_cli_profile(monkeypatch, tmp_path / "home", tmp_path / "bin")

    server_proc: subprocess.Popen[bytes] | None = None
    try:
        server_proc, base_url = _start_server(tmp_path)
        session_id = _create_session(base_url)
        with _prompt_hook_bridge(base_url, session_id, tmp_path) as (_factory, bridge_dir):
            argv = _installed_prompt_hook_argv(base_url, bridge_dir)
            control = _run_prompt_submit_hook(bridge_dir, "hello", argv)
            login.write_text("expired")
            time.sleep(_EXPIRY_WAIT_S)
            blocked = _run_prompt_submit_hook(bridge_dir, "try again", argv)
            login.write_text("relogin")
            recovered = _run_prompt_submit_hook(bridge_dir, "hello after re-login", argv)
    finally:
        _terminate(server_proc)

    assert control.returncode == 0 and not control.stdout.strip(), control.stdout.decode()
    decision = json.loads(blocked.stdout)
    assert decision.get("decision") == "block", f"expired login did not block: {decision!r}"
    assert _RELOGIN_STEP in decision["reason"], decision["reason"]
    assert recovered.returncode == 0 and not recovered.stdout.strip(), recovered.stdout.decode()
