"""Own the lifetime and local reuse record of the two server planes."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import click
import httpx
import psutil

SETTING = "OMNIGENT_SERVER_TWO_PROCESS"
PARENT_FD = "OMNIGENT_PLANE_PARENT_FD"
TOKEN = "OMNIGENT_PLANE_TOKEN"
INTERNAL_SOCKET = "OMNIGENT_PLANE_INTERNAL_SOCKET"
PROJECT_SOCKET = "OMNIGENT_PLANE_PROJECT_SOCKET"
PUBLIC_FD = "OMNIGENT_PLANE_PUBLIC_FD"


def enabled() -> bool:
    return os.environ.get(SETTING, "").lower() in {"1", "true", "yes", "on"}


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

    runtime_signature = server_config_signature()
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

        value = {
            "parent": _identity(os.getpid()),
            "children": [_identity(child.pid) for child in children],
            "signature": self.signature,
            "url": url,
            "ready": ready,
            "runtime_signature": server_config_signature(),
        }
        if self.local:
            value["local_signature"] = server_config_signature()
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


def watch_parent() -> None:
    """A pipe closes even after SIGKILL, so children cannot outlive their supervisor."""
    raw = os.environ.pop(PARENT_FD, None)
    if raw is None:
        return
    descriptor = int(raw)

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


def run_pair(
    lease: PairLease,
    *,
    arguments: list[str],
    host: str,
    port: int,
    listener: socket.socket | None,
    canonical: bool,
) -> None:
    """Start project first, then session, and stop the pair on any child exit."""
    children: list[subprocess.Popen[bytes]] = []
    lease.local = canonical or os.environ.get("OMNIGENT_PLANE_LOCAL_PAIR") == "1"
    read_fd, write_fd = os.pipe()
    shutdown = threading.Event()
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, lambda *_: shutdown.set())
    env = {
        **os.environ,
        TOKEN: secrets.token_hex(32),
        "OMNIGENT_RUNNER_TUNNEL_TOKEN": os.environ.get("OMNIGENT_RUNNER_TUNNEL_TOKEN")
        or secrets.token_hex(32),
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
            child_args = [*arguments, "--plane", plane]
            if plane == "project":
                # Agent installation belongs to session; project is read-only.
                while "--agent" in child_args:
                    index = child_args.index("--agent")
                    del child_args[index : index + 2]
            child = subprocess.Popen(
                [sys.executable, "-P", "-m", "omnigent.cli", "server", *child_args],
                env=child_env,
                pass_fds=tuple(descriptors),
                start_new_session=True,
            )
            children.append(child)
            lease.write(children, url, ready=False)
            if plane == "project":
                transport = httpx.HTTPTransport(uds=env[PROJECT_SOCKET])
                with httpx.Client(
                    transport=transport, base_url="http://project-plane", timeout=1
                ) as client:
                    _wait_ready(children, client, shutdown)
            else:
                with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
                    _wait_ready(children, client, shutdown)
        lease.write(children, url, ready=True)
        if canonical:
            from omnigent.host.local_server import register_local_server

            register_local_server(port)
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
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if canonical:
            from omnigent.host.local_server import clear_local_server_record

            clear_local_server_record()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
