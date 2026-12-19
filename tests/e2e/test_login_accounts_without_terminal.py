"""``omnigent login`` must be able to sign in to an accounts server without a terminal.

A host that runs in a container or under a service manager has no terminal to
answer the username and password prompts. ``--username`` with
``--password-stdin``, or ``OMNIGENT_LOGIN_USERNAME`` with
``OMNIGENT_LOGIN_PASSWORD``, supply both instead.

This drives the real journey: a real ``omnigent server`` accounts subprocess
and the real ``omnigent login`` command started without a PTY and in its own
session, so it has no controlling terminal to fall back on. The stored token
must then be accepted by the server.

Usage::

    python -m pytest tests/e2e/test_login_accounts_without_terminal.py -v --timeout=300
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests._helpers.compat import apply_server_env, compat_server_cwd, server_executable
from tests._helpers.live_server import find_free_port

_REPO_ROOT = Path(__file__).resolve().parents[2]

_COOKIE_SECRET_HEX = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2"
_ADMIN_USERNAME = "nasadmin"
# Spaces, quotes and shell metacharacters: a password must arrive unchanged.
_ADMIN_PASSWORD = " p@ss w0rd'$\"% "
_SERVER_HEALTH_TIMEOUT_S = 60.0
_LOGIN_TIMEOUT_S = 60
# Prints the token ``omnigent login`` stored for the server URL in argv[1], or nothing.
_PRINT_STORED_TOKEN = (
    'import sys; from omnigent.cli_auth import load_token; print(load_token(sys.argv[1]) or "")'
)


def _await_health(base_url: str, log_path: Path) -> None:
    deadline = time.monotonic() + _SERVER_HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/health", timeout=2, trust_env=False).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    tail = log_path.read_text()[-3000:] if log_path.exists() else "(no log)"
    raise RuntimeError(f"accounts server did not become healthy. Log:\n{tail}")


@pytest.fixture()
def accounts_server(tmp_path: Path) -> Iterator[str]:
    """Run a real ``omnigent server`` subprocess with accounts auth enabled."""
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    log_path = tmp_path / "server.log"

    env = {**os.environ}
    env["OMNIGENT_AUTH_PROVIDER"] = "accounts"
    env["OMNIGENT_ACCOUNTS_COOKIE_SECRET"] = _COOKIE_SECRET_HEX
    env["OMNIGENT_ACCOUNTS_BASE_URL"] = base_url
    env["OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME"] = _ADMIN_USERNAME
    env["OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD"] = _ADMIN_PASSWORD
    env.pop("OMNIGENT_OIDC_ISSUER", None)
    apply_server_env(env, _REPO_ROOT)

    log_handle = open(log_path, "w")  # noqa: SIM115 -- handle lives for the subprocess
    proc = subprocess.Popen(
        [
            server_executable(),
            "-m",
            "omnigent.cli",
            "server",
            "--port",
            str(port),
            "--database-uri",
            f"sqlite:///{tmp_path / 'e2e.db'}",
            "--artifact-location",
            str(artifact_dir),
        ],
        env=env,
        cwd=compat_server_cwd(),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    try:
        _await_health(base_url, log_path)
        yield base_url
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_handle.close()


def _client_env(home: Path) -> dict[str, str]:
    """Environment for a CLI subprocess with its own home and no inherited login settings."""
    env = {**os.environ}
    env["PYTHONPATH"] = f"{_REPO_ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}"
    env["HOME"] = str(home)
    for var in ("OMNIGENT_LOGIN_USERNAME", "OMNIGENT_LOGIN_PASSWORD", "OMNIGENT_DATA_DIR"):
        env.pop(var, None)
    return env


def _login(
    server: str, env: dict[str, str], args: list[str], stdin: str | None
) -> subprocess.CompletedProcess[str]:
    """Run ``omnigent login`` with no terminal: piped or closed stdin, own session."""
    return subprocess.run(
        [sys.executable, "-m", "omnigent.cli", "login", *args, server],
        env=env,
        cwd=str(_REPO_ROOT),
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_LOGIN_TIMEOUT_S,
        start_new_session=True,
    )


def _assert_stored_token_is_accepted(server: str, env: dict[str, str]) -> None:
    """The token ``login`` stored must authenticate as the admin against the server."""
    stored = subprocess.run(
        [
            sys.executable,
            "-c",
            _PRINT_STORED_TOKEN,
            server,
        ],
        env=env,
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=_LOGIN_TIMEOUT_S,
        check=True,
    )
    token = stored.stdout.strip()
    assert token, "login reported success but stored no token"
    me = httpx.get(
        f"{server}/v1/me",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
        trust_env=False,
    )
    assert me.status_code == 200, me.text
    assert me.json()["user_id"] == _ADMIN_USERNAME


def test_login_with_password_on_stdin_needs_no_terminal(
    accounts_server: str, tmp_path: Path
) -> None:
    """``--username`` + ``--password-stdin`` sign in and store a token the server accepts."""
    home = tmp_path / "home"
    home.mkdir()
    env = _client_env(home)

    result = _login(
        accounts_server,
        env,
        ["--username", _ADMIN_USERNAME, "--password-stdin"],
        stdin=_ADMIN_PASSWORD + "\n",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Logged in as {_ADMIN_USERNAME}" in result.stdout
    assert "Password" not in result.stdout + result.stderr
    _assert_stored_token_is_accepted(accounts_server, env)


def test_login_with_credentials_in_environment_needs_no_stdin(
    accounts_server: str, tmp_path: Path
) -> None:
    """``OMNIGENT_LOGIN_USERNAME`` + ``OMNIGENT_LOGIN_PASSWORD`` sign in with stdin closed."""
    home = tmp_path / "home"
    home.mkdir()
    env = _client_env(home)
    login_env = {
        **env,
        "OMNIGENT_LOGIN_USERNAME": _ADMIN_USERNAME,
        "OMNIGENT_LOGIN_PASSWORD": _ADMIN_PASSWORD,
    }

    result = _login(accounts_server, login_env, [], stdin=None)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Logged in as {_ADMIN_USERNAME}" in result.stdout
    _assert_stored_token_is_accepted(accounts_server, env)


def test_login_with_wrong_password_on_stdin_fails_and_stores_nothing(
    accounts_server: str, tmp_path: Path
) -> None:
    """A wrong password exits non-zero with the generic message and leaves no token."""
    home = tmp_path / "home"
    home.mkdir()
    env = _client_env(home)

    result = _login(
        accounts_server,
        env,
        ["--username", _ADMIN_USERNAME, "--password-stdin"],
        stdin="not-the-password\n",
    )

    assert result.returncode != 0
    assert "Invalid username or password" in result.stdout + result.stderr
    assert not (home / ".omnigent" / "auth_tokens.json").exists()


def test_host_signs_itself_in_from_the_environment(accounts_server: str, tmp_path: Path) -> None:
    """``omnigent host`` with the login variables set connects with no stored login.

    This is all a container has to start: there is no separate
    ``omnigent login`` step and no terminal.
    """
    home = tmp_path / "home"
    home.mkdir()
    env = _client_env(home)
    host_env = {
        **env,
        "OMNIGENT_LOGIN_USERNAME": _ADMIN_USERNAME,
        "OMNIGENT_LOGIN_PASSWORD": _ADMIN_PASSWORD,
    }
    log_path = tmp_path / "host.log"

    with open(log_path, "w") as log_handle:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "omnigent.cli",
                "host",
                "--server",
                accounts_server,
                "--non-interactive",
            ],
            env=host_env,
            cwd=str(_REPO_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + _LOGIN_TIMEOUT_S
            while time.monotonic() < deadline and proc.poll() is None:
                if "Connected as" in log_path.read_text():
                    break
                time.sleep(0.5)
            output = log_path.read_text()
            assert "Connected as" in output, output[-3000:]
            assert f"Logged in as {_ADMIN_USERNAME}" in output
            _assert_stored_token_is_accepted(accounts_server, env)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)
