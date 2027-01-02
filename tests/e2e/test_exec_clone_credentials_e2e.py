"""Exec-model launchers clone a private GitHub repo as the owner before the host starts.

Real ``ExecModelHostLauncher.start_host`` and real Git, with commands run in a
local shell instead of a sandbox. A loopback stand-in serves the server's
credential endpoint, and :class:`FakeGitHub` serves the private repo at its
``github.com`` URL, so Git's real github.com-scoped helper chain is exercised.
No sandbox provider, server or LLM is required.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import click
import pytest

from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.onboarding.sandboxes.base import (
    CloneCredentials,
    RemoteCommandResult,
    SandboxLauncher,
    render_clone_credentials_command,
)
from omnigent.onboarding.sandboxes.types import RepoWorkspace
from tests.e2e._fake_github_https import FakeGitHub, make_bare_repo

_ORG_REPO = "acme/private-widget"
_REPO = RepoWorkspace(url=f"https://github.com/{_ORG_REPO}.git", branch=None, repo_name="widget")
_HOST_ID = "host-e2e"
_LAUNCH_TOKEN = "launch-token-e2e"
_OWNER_TOKEN = "owner-github-token"
_SHARED_TOKEN = "shared-fleet-git-token"

# Match the system-scope helper in deploy/docker/Dockerfile.
_IMAGE_CREDENTIAL_HELPER = (
    '!f() { [ "$1" = get ] || return 0; [ -n "$GIT_TOKEN" ] || return 0; '
    'printf "username=%s\\npassword=%s\\n" "${GIT_USERNAME:-x-access-token}" "$GIT_TOKEN"; }; f'
)


class _LocalShellLauncher(SandboxLauncher):
    """Exec-model launcher whose "sandbox" is a local shell with an isolated home."""

    provider: ClassVar[str] = "local-shell"

    def __init__(self, env: dict[str, str]) -> None:
        self._env = env
        self.backgrounded: list[str] = []

    def prepare(self) -> None:  # pragma: no cover - unused preflight stub
        pass

    def provision(self, name: str) -> str:  # pragma: no cover - unused stub
        return "local"

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        proc = subprocess.run(
            ["bash", "-c", command],
            env=self._env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if check and proc.returncode != 0:
            raise click.ClickException(
                f"Remote command failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return RemoteCommandResult(proc.returncode, proc.stdout, proc.stderr)

    def run_background(
        self, sandbox_id: str, command: str, *, log_path: str = "/tmp/omnigent-host.log"
    ) -> RemoteCommandResult:
        # The host launch is out of scope: the clone has already happened.
        self.backgrounded.append(command)
        return RemoteCommandResult(0, "", "")


class _CredentialEndpoint:
    """Loopback ``/v1/hosts/{id}/credentials/github`` with a switchable link state."""

    def __init__(self) -> None:
        self.connected = True
        # A non-200 status makes the probe inconclusive (e.g. a server error).
        self.status = 200
        self.requests: list[bool] = []
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                valid = (
                    self.path == f"/v1/hosts/{_HOST_ID}/credentials/github"
                    and self.headers.get(MANAGED_HOST_TOKEN_HEADER) == _LAUNCH_TOKEN
                )
                endpoint.requests.append(valid)
                body: dict[str, object] = (
                    {
                        "connected": True,
                        "login": "owner",
                        "username": "x-access-token",
                        "token": _OWNER_TOKEN,
                    }
                    if endpoint.connected
                    else {"connected": False}
                )
                self.send_response(endpoint.status if valid else 401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def endpoint() -> Iterator[_CredentialEndpoint]:
    server = _CredentialEndpoint()
    yield server
    server.close()


def _sandbox_env(
    tmp_path: Path, proxy_url: str, *, python_dir: Path | None = None
) -> dict[str, str]:
    """A sandbox-like env: own HOME, the image's system helper, github.com via the proxy."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    system_config = tmp_path / "gitconfig-system"
    subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(system_config),
            "credential.helper",
            _IMAGE_CREDENTIAL_HELPER,
        ],
        check=True,
    )
    bin_dir = python_dir or Path(sys.executable).parent
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(home),
        "IS_SANDBOX": "1",
        "GIT_CONFIG_SYSTEM": str(system_config),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSL_NO_VERIFY": "1",
        "https_proxy": proxy_url,
        "no_proxy": "127.0.0.1,localhost",
        "NO_PROXY": "127.0.0.1,localhost",
    }


def _start_host(launcher: SandboxLauncher, server_url: str) -> str:
    return launcher.start_host(
        "local",
        token=_LAUNCH_TOKEN,
        host_id=_HOST_ID,
        host_name="e2e",
        server_url=server_url,
        repos=[_REPO],
    )


def test_linked_owner_clones_private_repo_with_their_token(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """The clone authenticates as the linked owner, though the host has not started yet."""
    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _OWNER_TOKEN) as github:
        launcher = _LocalShellLauncher(_sandbox_env(tmp_path, github.proxy_url))

        workspace = _start_host(launcher, endpoint.url)

        assert workspace == str(tmp_path / "home/workspace/widget")
        assert (
            Path(workspace) / "README.md"
        ).read_text() == f"{_ORG_REPO}: a private repository\n"
        assert github.saw_authenticated_request
    assert endpoint.requests and all(endpoint.requests)
    assert launcher.backgrounded, "the host launches after the clone"


def test_unlinked_owner_clones_with_the_image_shared_token(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """A confirmed not-linked owner keeps the image's shared ``$GIT_TOKEN`` helper."""
    endpoint.connected = False
    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _SHARED_TOKEN) as github:
        env = _sandbox_env(tmp_path, github.proxy_url) | {"GIT_TOKEN": _SHARED_TOKEN}
        launcher = _LocalShellLauncher(env)

        workspace = _start_host(launcher, endpoint.url)

        assert (Path(workspace) / "README.md").is_file()
        assert github.saw_authenticated_request
    assert endpoint.requests == [True]


def test_without_credential_wiring_the_private_clone_fails(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """
    Control case: without the credential step, a linked owner's private clone
    fails, because the image's helper has no token to offer.
    """
    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _OWNER_TOKEN) as github:
        launcher = _LocalShellLauncher(_sandbox_env(tmp_path, github.proxy_url))

        with pytest.raises(click.ClickException, match="could not read Username"):
            launcher.prepare_workspace("local", repos=[_REPO])
    assert endpoint.requests == []


def test_image_python_without_omnigent_aborts_before_cloning(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """
    If the sandbox's ``python3`` cannot import omnigent, the launch fails with
    the cause instead of cloning a linked owner's repo under the shared token.
    """
    bare_python = tmp_path / "bare-python"
    bare_python.mkdir()
    # An interpreter that cannot import omnigent: -S drops site-packages.
    (bare_python / "python3").write_text(f'#!/bin/sh\nexec {sys.executable} -S "$@"\n')
    (bare_python / "python3").chmod(0o755)
    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _SHARED_TOKEN) as github:
        env = _sandbox_env(tmp_path, github.proxy_url, python_dir=bare_python)
        launcher = _LocalShellLauncher(env | {"GIT_TOKEN": _SHARED_TOKEN})

        with pytest.raises(click.ClickException, match="No module named 'omnigent'") as caught:
            _start_host(launcher, endpoint.url)

        assert _LAUNCH_TOKEN not in caught.value.message
        assert not github.saw_authenticated_request
    assert not (tmp_path / "home/workspace/widget").exists()
    assert not launcher.backgrounded


def test_inconclusive_probe_fails_closed_without_using_the_shared_token(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """
    A server error is not "not linked": the broker is still installed, so the
    clone fails visibly instead of quietly using the image's shared token.
    """
    endpoint.status = 500
    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _SHARED_TOKEN) as github:
        env = _sandbox_env(tmp_path, github.proxy_url) | {"GIT_TOKEN": _SHARED_TOKEN}
        launcher = _LocalShellLauncher(env)

        with pytest.raises(click.ClickException, match="failed to clone repository"):
            _start_host(launcher, endpoint.url)

        assert not github.saw_authenticated_request
    assert not launcher.backgrounded


def test_missing_launch_token_aborts_instead_of_using_the_shared_token(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """
    A provider that loses the token's env var must not look like an unlinked
    owner: the launch aborts before cloning with the image's shared token.
    """

    class _TokenDroppingLauncher(_LocalShellLauncher):
        def run_clone_credentials_command(
            self, sandbox_id: str, credentials: CloneCredentials
        ) -> RemoteCommandResult:
            command = render_clone_credentials_command(credentials.server_url, credentials.host_id)
            return self.run(sandbox_id, command, check=False)

    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _SHARED_TOKEN) as github:
        env = _sandbox_env(tmp_path, github.proxy_url) | {"GIT_TOKEN": _SHARED_TOKEN}
        launcher = _TokenDroppingLauncher(env)

        with pytest.raises(click.ClickException, match="launch token is missing"):
            _start_host(launcher, endpoint.url)

        assert not github.saw_authenticated_request
    assert endpoint.requests == []


def test_locked_git_config_aborts_before_cloning(
    tmp_path: Path, endpoint: _CredentialEndpoint
) -> None:
    """
    The library's git writes are best-effort. When git cannot record the helper,
    the step says so and the launch aborts rather than cloning with the
    image's shared token.
    """
    make_bare_repo(tmp_path / "repos", _ORG_REPO)
    with FakeGitHub(tmp_path / "repos", "x-access-token", _SHARED_TOKEN) as github:
        env = _sandbox_env(tmp_path, github.proxy_url) | {"GIT_TOKEN": _SHARED_TOKEN}
        # A stale lock blocks git config writes but not reads, so without the
        # check the clone would quietly succeed with the shared token.
        (tmp_path / "home" / ".gitconfig.lock").write_text("")
        launcher = _LocalShellLauncher(env)

        with pytest.raises(click.ClickException, match="did not record") as caught:
            _start_host(launcher, endpoint.url)

        assert _LAUNCH_TOKEN not in caught.value.message
        assert not github.saw_authenticated_request
    assert not (tmp_path / "home/workspace/widget").exists()
