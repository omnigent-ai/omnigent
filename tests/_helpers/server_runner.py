"""An isolated real server and explicitly started runner for local regressions."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx

from omnigent.host.identity_env import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR
from omnigent.runner.identity import token_bound_runner_id
from omnigent.server_listener import spawn_server_process
from omnigent.testing.process_reaper import reap_leaked_omnigent_processes
from tests._helpers.compat import (
    compat_runner_cwd,
    compat_runner_python,
    compat_server_cwd,
    compat_server_python,
)
from tests._helpers.live_server import isolated_process_env, terminate_process


class ServerRunner:
    """Own process handles; leave sessions and fault injection to the caller."""

    def __init__(
        self,
        root: Path,
        resources: ExitStack,
        *,
        server_bootstrap: str | None,
        server_env: Mapping[str, str | None],
        base_env: Mapping[str, str] | None,
        server_cwd: Path | None,
        workspace: Path | None,
        database_uri: str | None,
        artifact_location: Path | None,
        binding_token: str,
        health_timeout: float,
        poll_interval: float,
        server_args: Sequence[str] = (),
    ) -> None:
        self.root = root
        self.workspace = workspace if workspace is not None else root / "workspace"
        self.runner_home = root / "home"
        self.server_home = root / "server-home"
        for path in (self.workspace, self.runner_home, self.server_home):
            path.mkdir(parents=True, exist_ok=True)
        self._listener = resources.enter_context(socket.create_server(("127.0.0.1", 0)))
        self.port = self._listener.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.database_uri = database_uri or f"sqlite:///{root / 'chat.db'}"
        self.artifact_location = artifact_location or root / "artifacts"
        self.runner_id = token_bound_runner_id(binding_token)
        self.host_id = secrets.token_hex(16)
        self._token = binding_token
        self._resources = resources
        self._client = resources.enter_context(httpx.Client(trust_env=False))
        self._health_timeout = health_timeout
        self._poll_interval = poll_interval
        self._server_bootstrap = server_bootstrap
        self._server_args = list(server_args)
        self._server_env = dict(server_env)
        self._base_env = dict(base_env) if base_env is not None else None
        self._server_cwd = server_cwd
        self.server: subprocess.Popen[bytes] | None = None
        self.runner: subprocess.Popen[bytes] | None = None
        self.host: subprocess.Popen[bytes] | None = None

    def _spawn(
        self,
        name: str,
        args: list[str],
        home: Path,
        env: Mapping[str, str | None],
        *,
        cwd: Path | None = None,
        listener: socket.socket | None = None,
    ) -> subprocess.Popen[bytes]:
        log = self._resources.enter_context(self.log_path(name).open("ab"))
        pinned_python = compat_server_python() if name == "server" else compat_runner_python()
        if pinned_python is not None:
            # Neither the checkout cwd nor PYTHONPATH may shadow the pinned build.
            env = {**env, "PYTHONPATH": None}
            neutral_cwd = compat_server_cwd() if name == "server" else compat_runner_cwd()
            assert neutral_cwd is not None
            cwd = Path(neutral_cwd)
            if listener is not None:
                listener.close()
                listener = None
        proc = spawn_server_process(
            [pinned_python or sys.executable, *args],
            listener=listener,
            env=isolated_process_env(home, env, self._base_env),
            cwd=cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self._resources.callback(terminate_process, proc)
        return proc

    def log_path(self, name: str) -> Path:
        """Return the captured output path for the server or runner process."""
        return self.root / f"{name}.log"

    def log_tail(self) -> str:
        """Include captured output and rolling process logs in startup failures."""
        paths = set(self.root.glob("*.log"))
        for home in (self.runner_home, self.server_home):
            paths.update((home / ".omnigent" / "logs").rglob("*.log"))
        tails = []
        for path in sorted(paths):
            try:
                tails.append(
                    f"{path.relative_to(self.root)}:\n{path.read_text(errors='replace')[-3000:]}"
                )
            except OSError:
                continue
        return "\n".join(tails)

    def _wait_ready(self, *, runner: bool = False, host: bool = False) -> None:
        if host:
            url = f"{self.base_url}/v1/hosts"
        elif runner:
            url = f"{self.base_url}/v1/runners/{self.runner_id}/status"
        else:
            url = f"{self.base_url}/health"
        deadline = time.monotonic() + self._health_timeout
        last = "not polled"
        while time.monotonic() < deadline:
            for proc in (self.server, self.runner, self.host):
                assert proc is None or proc.poll() is None, (
                    f"Process exited with code {proc.returncode} before {url} was ready.\n"
                    f"{self.log_tail()}"
                )
            try:
                if runner:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._client.get(
                        f"{self.base_url}/health", timeout=min(2.0, remaining)
                    ).raise_for_status()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                response = self._client.get(url, timeout=min(2.0, remaining))
                last = f"HTTP {response.status_code}: {response.text[:300]}"
                if time.monotonic() >= deadline:
                    break
                if response.status_code == 200:
                    if host:
                        # A persisted online row can precede tunnel registration.
                        for row in response.json().get("hosts", []):
                            if row.get("status") != "online" or row.get("host_id") != self.host_id:
                                continue
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            rpc = self._client.get(
                                f"{self.base_url}/v1/hosts/{row['host_id']}/filesystem",
                                params={"limit": 1},
                                timeout=min(2.0, remaining),
                            )
                            if rpc.status_code == 200 and time.monotonic() < deadline:
                                return
                            last = f"Host RPC HTTP {rpc.status_code}: {rpc.text[:300]}"
                    elif not runner or response.json().get("online") is True:
                        return
            except (httpx.HTTPError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            time.sleep(min(self._poll_interval, max(0.0, deadline - time.monotonic())))
        raise AssertionError(f"{url} never became ready: {last}\n{self.log_tail()}")

    def start_server(self, *, wait_ready: bool = True) -> None:
        """Start the server, preserving its database and endpoint on restart."""
        assert self.server is None or self.server.poll() is not None
        args = ["-c", self._server_bootstrap] if self._server_bootstrap else ["-m", "omnigent.cli"]
        if self._listener.fileno() < 0:
            self._listener = self._resources.enter_context(
                socket.create_server(("127.0.0.1", self.port))
            )
        try:
            self.server = self._spawn(
                "server",
                [
                    *args,
                    "server",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                    "--database-uri",
                    self.database_uri,
                    "--artifact-location",
                    str(self.artifact_location),
                    *self._server_args,
                ],
                self.server_home,
                {"OMNIGENT_RUNNER_TUNNEL_TOKEN": self._token, **self._server_env},
                cwd=self._server_cwd,
                listener=self._listener,
            )
        finally:
            self._listener.close()
        if wait_ready:
            self._wait_ready()

    def restart_server(self, *, env: Mapping[str, str | None] | None = None) -> None:
        """Clear in-memory server state and await the existing runner's reconnect."""
        terminate_process(self.server)
        if env is not None:
            self._server_env.update(env)
        self.start_server()
        if self.runner is not None:
            self._wait_ready(runner=True)

    def start_host(
        self,
        *,
        env: Mapping[str, str | None] | None = None,
        cwd: Path | None = None,
    ) -> None:
        """Start this stack's host and wait until its tunnel answers an RPC."""
        assert self.host is None, "host already started"
        if env is not None and {HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR} & env.keys():
            raise ValueError("Host identity is owned by the isolated stack")
        self.host = self._spawn(
            "host",
            ["-m", "omnigent.host._daemon_entry", "--server", self.base_url],
            self.runner_home,
            {
                **(env or {}),
                HOST_ID_ENV_VAR: self.host_id,
                HOST_NAME_ENV_VAR: f"server-runner-{self.host_id[:8]}",
            },
            cwd=cwd,
        )
        self._wait_ready(host=True)

    def start_runner(
        self,
        *,
        bootstrap: str | None = None,
        env: Mapping[str, str | None] | None = None,
        cwd: Path | None = None,
        python_args: Sequence[str] = (),
        wait_ready: bool = True,
    ) -> None:
        """Start the runner; callers may observe startup themselves with wait_ready=False."""
        assert self.runner is None, "runner already started"
        args = ["-c", bootstrap] if bootstrap else ["-m", "omnigent.runner._entry"]
        self.runner = self._spawn(
            "runner",
            [*python_args, *args],
            self.runner_home,
            {
                "OMNIGENT_RUNNER_ID": self.runner_id,
                "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": self._token,
                "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
                "RUNNER_SERVER_URL": self.base_url,
                "OMNIGENT_RUNNER_WORKSPACE": str(self.workspace),
                **(env or {}),
            },
            cwd=cwd,
        )
        if wait_ready:
            self._wait_ready(runner=True)


def _reap(scope: Path) -> None:
    _, survivors = reap_leaked_omnigent_processes(scope)
    assert not survivors, f"Processes survived cleanup for {scope}: {survivors}"


@contextmanager
def server_runner(
    root: Path,
    *,
    server_bootstrap: str | None = None,
    server_env: Mapping[str, str | None] | None = None,
    base_env: Mapping[str, str] | None = None,
    server_cwd: Path | None = None,
    workspace: Path | None = None,
    database_uri: str | None = None,
    artifact_location: Path | None = None,
    binding_token: str | None = None,
    health_timeout: float = 120.0,
    poll_interval: float = 1.0,
    wait_ready: bool = True,
    server_args: Sequence[str] = (),
) -> Iterator[ServerRunner]:
    """Yield a ready server; explicitly call start_runner with scenario overrides.

    A supplied base_env replaces ambient inheritance for both processes.
    Environment overrides set values; None removes a variable. ``server_args``
    are appended to the server CLI (for example ``--config path``).
    Set wait_ready=False to start both processes before waiting for the runner.
    Cleanup applies even when readiness fails. Detached Omnigent descendants
    are attributed only to this stack's directories, never the whole machine.
    """
    with ExitStack() as resources:
        stack = ServerRunner(
            root,
            resources,
            server_bootstrap=server_bootstrap,
            server_env=server_env or {},
            base_env=base_env,
            server_cwd=server_cwd,
            workspace=workspace,
            database_uri=database_uri,
            artifact_location=artifact_location,
            binding_token=binding_token or secrets.token_urlsafe(32),
            health_timeout=health_timeout,
            poll_interval=poll_interval,
            server_args=server_args,
        )
        # Register before process callbacks so direct children terminate first.
        for scope in (root, stack.runner_home / ".omnigent", stack.server_home / ".omnigent"):
            resources.callback(_reap, scope)
        stack.start_server(wait_ready=wait_ready)
        yield stack
