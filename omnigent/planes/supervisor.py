"""Own the lifetime and local reuse record of the two server planes."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
import httpx
import psutil

PARENT_FD = "OMNIGENT_PLANE_PARENT_FD"
TOKEN = "OMNIGENT_PLANE_TOKEN"
INTERNAL_SOCKET = "OMNIGENT_PLANE_INTERNAL_SOCKET"
PROJECT_SOCKET = "OMNIGENT_PLANE_PROJECT_SOCKET"
PUBLIC_FD = "OMNIGENT_PLANE_PUBLIC_FD"
PAIR_REAP_S = 2.0
PAIR_STOP_MARGIN_S = 2.0

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChildTransport:
    """Private startup values consumed only for an explicitly supervised child."""

    token: str
    internal_socket: str
    project_socket: str
    parent_fd: int
    public_fd: int | None
    database_uri: str | None = None
    conversation_database_uri: str | None = None
    artifact_location: str | None = None


def consume_child_transport(*, supervised: bool) -> ChildTransport | None:
    """Remove private startup values before application code can spawn descendants."""
    values = {
        key: os.environ.pop(key, None)
        for key in (TOKEN, INTERNAL_SOCKET, PROJECT_SOCKET, PARENT_FD, PUBLIC_FD)
    }
    if not supervised:
        return None
    token, internal, project, parent, public = (
        values[key] for key in (TOKEN, INTERNAL_SOCKET, PROJECT_SOCKET, PARENT_FD, PUBLIC_FD)
    )
    if not token or not internal or not project or parent is None:
        raise click.UsageError("--plane-child requires private supervisor startup values.")
    try:
        return ChildTransport(
            token,
            internal,
            project,
            int(parent),
            int(public) if public is not None else None,
            os.environ.pop("OMNIGENT_DATABASE_URI", None),
            os.environ.pop("OMNIGENT_CONVERSATION_DATABASE_URI", None),
            os.environ.pop("OMNIGENT_ARTIFACT_LOCATION", None),
        )
    except ValueError:
        raise click.UsageError("Invalid supervisor file descriptor.") from None


def _process(entry: dict[str, Any]) -> psutil.Process | None:
    try:
        process = psutil.Process(entry["pid"])
        if process.create_time() == entry["created"] and process.status() != psutil.STATUS_ZOMBIE:
            return process
    except (KeyError, TypeError, psutil.Error):
        pass
    return None


def _identity(pid: int) -> dict[str, Any]:
    return {"pid": pid, "created": psutil.Process(pid).create_time()}


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def signature(options: dict[str, Any]) -> str:
    # Record a digest, never CLI secrets such as the initial admin password.
    config = {
        key: value for key, value in options.items() if key not in {"background", "auto_open"}
    }
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def reusable(root: Path, expected: str, *, canonical: bool = False) -> str | None:
    record = _read(root / "plane-pair.json")
    from omnigent.host.local_server import server_config_signature

    runtime_signature = server_config_signature(two_process=True)
    matches = record.get("runtime_signature") == runtime_signature and (
        record.get("signature") == expected
        or (canonical and record.get("local_signature") == runtime_signature)
    )
    if not matches or not record.get("ready"):
        return None
    entries = [record.get("parent", {}), *record.get("children", [])]
    if len(entries) != 3 or not all(_process(entry) for entry in entries):
        return None
    try:
        response = httpx.get(record["url"] + "/health", timeout=2, trust_env=False)
        return record["url"] if response.status_code == 200 else None
    except (KeyError, httpx.HTTPError):
        return None


class PairLease:
    """Serialize startup and recover only children with matching process identities."""

    def __init__(self, root: Path, config_signature: str) -> None:
        self.root = root
        self.signature = config_signature
        self.record = root / "plane-pair.json"
        self.local = False
        self.shutdown_grace_s: float | None = None
        self._lock: Any = None

    def __enter__(self) -> PairLease:
        if os.name != "posix":
            raise click.ClickException(
                "Two-process server mode requires POSIX process supervision."
            )
        import fcntl

        self.root.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.root / "plane-pair.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self._lock = os.fdopen(descriptor, "w")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock.close()
            raise click.ClickException(
                "The two-process server is already running or starting."
            ) from None
        old = _read(self.record)
        children = [process for entry in old.get("children", []) if (process := _process(entry))]
        for process in children:
            with contextlib.suppress(psutil.Error):
                process.terminate()
        _, alive = psutil.wait_procs(children, timeout=10)
        for process in alive:
            with contextlib.suppress(psutil.Error):
                process.kill()
        psutil.wait_procs(alive, timeout=5)
        for name in ("plane-session.sock", "plane-project.sock"):
            (self.root / name).unlink(missing_ok=True)
        return self

    def write(self, children: list[subprocess.Popen[bytes]], url: str, *, ready: bool) -> None:
        from omnigent.host.local_server import server_config_signature

        value: dict[str, Any] = {
            "parent": _identity(os.getpid()),
            "children": [_identity(child.pid) for child in children],
            "signature": self.signature,
            "url": url,
            "ready": ready,
            "runtime_signature": server_config_signature(two_process=True),
        }
        if self.local:
            value["local_signature"] = server_config_signature(two_process=True)
        if self.shutdown_grace_s is not None:
            value["shutdown_grace_s"] = self.shutdown_grace_s
        temporary = self.record.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
        temporary.replace(self.record)

    def __exit__(self, *_exc: object) -> None:
        self.record.unlink(missing_ok=True)
        for name in ("plane-session.sock", "plane-project.sock"):
            (self.root / name).unlink(missing_ok=True)
        if self._lock is not None:
            self._lock.close()


def watch_parent(descriptor: int) -> None:
    """A pipe closes even after SIGKILL, so children cannot outlive their supervisor."""

    def watch() -> None:
        try:
            os.read(descriptor, 1)
            os.kill(os.getpid(), signal.SIGTERM)
        finally:
            os.close(descriptor)

    threading.Thread(target=watch, name="plane-parent-watch", daemon=True).start()


def _wait_ready(
    children: list[subprocess.Popen[bytes]], client: httpx.Client, shutdown: threading.Event
) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if shutdown.is_set():
            raise click.ClickException("Server pair stopped during startup.")
        for child in children:
            if child.poll() is not None:
                raise click.ClickException(
                    f"Server plane exited during startup (status {child.returncode})."
                )
        try:
            if client.get("/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise click.ClickException("Server plane did not become ready within 90 seconds.")


def child_command(
    plane: str, arguments: list[str], environment: dict[str, str]
) -> tuple[list[str], dict[str, str]]:
    """Build a plane child's command and startup environment without launching it."""
    args = [*arguments, "--plane", plane, "--plane-child"]
    environment = dict(environment)
    # Resolved credentials must not become visible through the process command line.
    for option, variable in (
        ("--database-uri", "OMNIGENT_DATABASE_URI"),
        ("--conversation-database-uri", "OMNIGENT_CONVERSATION_DATABASE_URI"),
        ("--artifact-location", "OMNIGENT_ARTIFACT_LOCATION"),
    ):
        if option in args:
            index = args.index(option)
            environment[variable] = args[index + 1]
            del args[index : index + 2]
    if plane == "project":
        while "--agent" in args:
            index = args.index("--agent")
            del args[index : index + 2]
    return [sys.executable, "-P", "-m", "omnigent.cli", "server", *args], environment


def shutdown_grace(drain_s: float) -> float:
    """Return the time allowed for each child's graceful shutdown."""
    from omnigent.host.local_server import _STOP_GRACE_S
    from omnigent.server.graceful_shutdown import SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S

    # Lifespan draining follows uvicorn's connection wait; retain the usual teardown allowance.
    return drain_s + SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S + _STOP_GRACE_S


def stop_recorded_pair(root: Path, pid: int) -> bool:
    """Stop a matching pair, falling back to legacy stop for older records."""
    record = _read(root / "plane-pair.json")
    grace = record.get("shutdown_grace_s")
    if (
        not isinstance(grace, (float, int))
        or isinstance(grace, bool)
        or not math.isfinite(grace)
        or grace < 0
        or record.get("parent", {}).get("pid") != pid
    ):
        return False
    parent = _process(record["parent"])
    if parent is None:
        # A reused supervisor PID is unsafe even for the legacy pid-only stop path.
        return True
    # Keep the snapshot: the supervisor can remove its record while stop is waiting.
    entries = [record["parent"], *record.get("children", [])]
    with contextlib.suppress(psutil.Error):
        parent.terminate()
    psutil.wait_procs([parent], timeout=grace + PAIR_REAP_S + PAIR_STOP_MARGIN_S)
    survivors = []
    for entry in entries:
        if (process := _process(entry)) is not None:
            with contextlib.suppress(psutil.Error):
                process.kill()
            survivors.append(process)
    psutil.wait_procs(survivors, timeout=PAIR_REAP_S)
    return True


def validate_socket_paths(root: Path) -> None:
    """Reject paths that cannot fit in the platform's Unix socket address."""
    limit = 104 if sys.platform == "darwin" else 108
    for name in ("plane-session.sock", "plane-project.sock"):
        if len(os.fsencode(root / name)) >= limit:
            raise click.ClickException(
                f"Two-process socket paths must be shorter than {limit} bytes; "
                "choose a shorter OMNIGENT_DATA_DIR."
            )


def run_pair(
    lease: PairLease,
    *,
    arguments: list[str],
    host: str,
    port: int,
    listener: socket.socket | None,
    canonical: bool,
    shutdown_drain_s: float = 0,
) -> None:
    """Start project first, then session, and stop the pair on any child exit."""
    children: list[subprocess.Popen[bytes]] = []
    validate_socket_paths(lease.root)
    lease.shutdown_grace_s = shutdown_grace(shutdown_drain_s)
    lease.local = canonical or os.environ.get("OMNIGENT_PLANE_LOCAL_PAIR") == "1"
    read_fd, write_fd = os.pipe()
    shutdown = threading.Event()
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, lambda *_: shutdown.set())
    env = {
        **os.environ,
        TOKEN: secrets.token_hex(32),
        INTERNAL_SOCKET: str(lease.root / "plane-session.sock"),
        PROJECT_SOCKET: str(lease.root / "plane-project.sock"),
        PARENT_FD: str(read_fd),
    }
    env.pop(PUBLIC_FD, None)
    url_host = f"[{host}]" if ":" in host else host
    url = f"http://{url_host}:{port}"
    try:
        for plane in ("project", "session"):
            child_env = dict(env)
            descriptors = [read_fd]
            if plane == "session" and listener is not None:
                descriptors.append(listener.fileno())
                child_env[PUBLIC_FD] = str(listener.fileno())
            child_args, child_env = child_command(plane, arguments, child_env)
            child = subprocess.Popen(
                child_args,
                env=child_env,
                pass_fds=tuple(descriptors),
                start_new_session=True,
            )
            children.append(child)
            lease.write(children, url, ready=False)
            if plane == "project":
                transport = httpx.HTTPTransport(uds=env[PROJECT_SOCKET])
                with httpx.Client(
                    transport=transport,
                    base_url="http://project-plane",
                    timeout=1,
                    headers={"X-Omnigent-Plane-Token": env[TOKEN]},
                ) as client:
                    _wait_ready(children, client, shutdown)
            else:
                with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
                    _wait_ready(children, client, shutdown)
        lease.write(children, url, ready=True)
        if canonical:
            from omnigent.host.local_server import register_local_server

            register_local_server(port, two_process=True)
        click.echo(f"Two-process server ready at {url}")
        while not shutdown.wait(0.1):
            for plane, child in zip(("project", "session"), children, strict=True):
                if child.poll() is not None:
                    raise click.ClickException(
                        f"The {plane} plane exited (status {child.returncode}); "
                        "stopping the server pair."
                    )
    finally:
        os.close(write_fd)
        os.close(read_fd)
        # Both children share deadlines, including time for application lifespan cleanup.
        started = time.monotonic()
        terminate_deadline = started + lease.shutdown_grace_s
        reap_deadline = terminate_deadline + PAIR_REAP_S
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=max(0, terminate_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
        for child in children:
            try:
                child.wait(timeout=max(0, reap_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _logger.warning("Plane child %s did not exit after SIGKILL", child.pid)
        if canonical:
            from omnigent.host.local_server import clear_local_server_record

            clear_local_server_record()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
