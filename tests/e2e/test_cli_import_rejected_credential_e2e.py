"""E2E: an import whose credential the server rejects says where the credential came from.

The CLI signs ``POST /v1/imports`` with the first credential it finds:
``OMNIGENT_REMOTE_AUTH_TOKEN``, then the saved ``omnigent login``, then ambient
Databricks credentials. When an earlier source holds a token another server or
workspace minted, the server answers 401 however often the user logs in again,
and stopping host processes can't help either: no host is involved.

Two real accounts-mode servers run on SQLite. The user signs in to server A
with the real ``omnigent login``, while ``OMNIGENT_REMOTE_AUTH_TOKEN`` holds a
real token server B issued. The real CLI imports a Claude Code transcript from
an isolated HOME into server A, one session (``--session``) and as a batch
(``--last``). Each run must fail with the server's 401, name the overriding
environment variable and the profile or workspace check, and not send the user
to ``omnigent stop``. The same import without the override then succeeds, so
the saved login was never the problem.

Run: uv run --no-sync pytest tests/e2e/test_cli_import_rejected_credential_e2e.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server, isolated_process_env
from tests.e2e.test_cli_import_rate_limit_e2e import _seed_claude_chats

_ADMIN = {"username": "admin", "password": "correct-horse-battery-staple"}


def _accounts_server_env(cookie_secret: str) -> dict[str, str | None]:
    """A multi-user accounts server that boots with :data:`_ADMIN`."""
    return {
        "OMNIGENT_AUTH_PROVIDER": "accounts",
        "OMNIGENT_LOCAL_SINGLE_USER": None,
        "OMNIGENT_ACCOUNTS_BASE_URL": "http://127.0.0.1",
        "OMNIGENT_ACCOUNTS_COOKIE_SECRET": cookie_secret,
        "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": _ADMIN["username"],
        "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": _ADMIN["password"],
    }


def _cli(
    home: Path, args: list[str], *, env: dict[str, str | None], stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``omnigent <args>`` through ``main()`` with CLI state under *home*."""
    return subprocess.run(
        [sys.executable, "-c", "from omnigent.cli import main\n\nmain()\n", *args],
        env=isolated_process_env(
            home, {"TERM": "dumb", "COLUMNS": "200", "CLAUDE_CONFIG_DIR": None, **env}, None
        ),
        cwd=home,
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.timeout(240)
@pytest.mark.parametrize("selector", ["session", "batch"])
def test_import_rejected_credential_names_its_source(tmp_path: Path, selector: str) -> None:
    home = tmp_path / "cli-home"
    home.mkdir()
    (session_id,) = _seed_claude_chats(home, 1)
    with (
        isolated_local_server(tmp_path / "a", env=_accounts_server_env("a" * 64)) as server_a,
        isolated_local_server(tmp_path / "b", env=_accounts_server_env("b" * 64)) as server_b,
    ):
        login = _cli(
            home,
            ["login", server_a],
            env={},
            stdin=f"{_ADMIN['username']}\n{_ADMIN['password']}\n",
        )
        assert login.returncode == 0, login.stdout + login.stderr

        other = httpx.post(f"{server_b}/auth/login", json=_ADMIN, timeout=10.0)
        other.raise_for_status()
        other_token = other.json()["token"]

        target = ["--session", session_id] if selector == "session" else ["--last", "1"]
        import_args = ["import", "--harness", "claude", "--no-host", *target, "--server", server_a]
        result = _cli(home, import_args, env={"OMNIGENT_REMOTE_AUTH_TOKEN": other_token})
        # The saved login is valid: without the override, the same import succeeds.
        retried = _cli(home, import_args, env={})

    assert retried.returncode == 0, retried.stdout + retried.stderr
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "Import failed (401)" in output, output
    failures = []
    if "omnigent stop" in output or "stale host" in output:
        failures.append("the rejected credential was blamed on stale host processes")
    if "OMNIGENT_REMOTE_AUTH_TOKEN" not in output:
        failures.append("the hint doesn't name the credential that was sent")
    if "profile or workspace" not in output:
        failures.append("the hint doesn't say to check which profile or workspace minted it")
    if "Traceback" in output or "File an issue" in output:
        failures.append("the rejection was reported as a crash")
    assert not failures, "\n".join(failures) + "\n--- CLI output ---\n" + output
