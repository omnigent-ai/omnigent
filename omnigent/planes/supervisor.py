"""Own the lifetime and local reuse record of the two server planes."""

from __future__ import annotations

import contextlib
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

from omnigent.inner import _proc
from omnigent.util.server_url import format_host_port

PARENT_FD = "OMNIGENT_PLANE_PARENT_FD"
TOKEN = "OMNIGENT_PLANE_TOKEN"
INTERNAL_SOCKET = "OMNIGENT_PLANE_INTERNAL_SOCKET"
PROJECT_SOCKET = "OMNIGENT_PLANE_PROJECT_SOCKET"
PUBLIC_FD = "OMNIGENT_PLANE_PUBLIC_FD"
PAIR_REAP_S = 2.0
PAIR_STOP_MARGIN_S = 2.0

_logger = logging.getLogger(__name__)


class PairSurvivors(click.ClickException):
    def __init__(self, pids: list[int]) -> None:
        self.pids = pids
        self.managed_pair = False
        super().__init__(
            f"Server processes survived SIGKILL (PIDs {', '.join(map(str, pids))}); "
            "their pair record is retained."
        )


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
        started = _proc.process_create_time(entry["pid"])
        if (
            started is not None
            and started == entry["started"]
            and process.status() != psutil.STATUS_ZOMBIE
        ):
            return process
    except (KeyError, TypeError, psutil.Error):
        pass
    return None


def _identity(pid: int) -> dict[str, Any]:
    started = _proc.process_create_time(pid)
    if started is None:
        raise click.ClickException(
            "Cannot verify a server process identity; refusing to record it."
        )
    return {"pid": pid, "started": started}


def _reject_live_legacy(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        if isinstance(entry, dict) and "started" not in entry:
            pid = entry.get("pid")
            if isinstance(pid, int) and psutil.pid_exists(pid):
                raise click.ClickException(
                    "Cannot safely verify a legacy process identity; stop the original server "
                    "before replacing its record."
                )


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def reusable(root: Path) -> str | None:
    """A bare foreground start reuses a healthy local server, as the combined CLI does."""
    record = _read(root / "plane-pair.json")
    if not record.get("local_signature"):
        return None
    return _healthy_pair_url(record, root)


def _healthy_pair_url(record: dict[str, Any], root: Path) -> str | None:
    if record.get("stopping") and _process(record.get("parent", {})):
        raise click.ClickException(
            "The two-process server is stopping; wait for shutdown to finish."
        )
    if not record.get("ready"):
        return None
    entries = [record.get("parent", {}), *record.get("children", [])]
    if len(entries) != 3 or not all(_process(entry) for entry in entries):
        return None
    try:
        response = httpx.get(record["url"] + "/health", timeout=2, trust_env=False)
        if response.status_code != 200:
            return None
        # Require the project's exact empty 401 within 2 s to prove responsiveness without
        # sharing its child-only token; every other response or transport failure is unhealthy.
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(root / "plane-project.sock")),
            base_url="http://project-plane",
            timeout=2,
            trust_env=False,
        ) as client:
            response = client.get("/health")
        return record["url"] if response.status_code == 401 and response.content == b"" else None
    except (KeyError, httpx.HTTPError):
        return None


def recorded_local_pair(root: Path, *, signature: str | None, pid: int) -> bool:
    """Recognize a verified local pair after its caller's runtime settings have changed."""
    record = _read(root / "plane-pair.json")
    parent = record.get("parent")
    return (
        signature is not None
        and record.get("local_signature") == signature
        and isinstance(parent, dict)
        and parent.get("pid") == pid
        and _process(parent) is not None
    )


def local_pair_is_running(root: Path) -> bool:
    """Whether the local pair record names a supervisor that is still running."""
    record = _read(root / "plane-pair.json")
    parent = record.get("parent")
    return (
        bool(record.get("local_signature"))
        and isinstance(parent, dict)
        and _process(parent) is not None
    )


def local_pair_has_live_process(root: Path) -> bool:
    """Whether the local pair record names any process that is still running."""
    record = _read(root / "plane-pair.json")
    entries = [record.get("parent"), *record.get("children", [])]
    return bool(record.get("local_signature")) and any(
        isinstance(entry, dict) and _process(entry) is not None for entry in entries
    )


def adoptable(
    root: Path, *, expected_pid: int | None = None, expected_signature: str | None = None
) -> str | None:
    """Check runtime settings and child identities, optionally for a newly spawned supervisor."""
    from omnigent.host.local_server import server_config_signature

    log = _logger.debug if expected_pid is not None else _logger.warning
    try:
        record = _read(root / "plane-pair.json")
        if expected_pid is not None:
            parent = record.get("parent")
            if not isinstance(parent, dict) or parent.get("pid") != expected_pid:
                return None
        runtime = (
            expected_signature
            if expected_signature is not None
            else server_config_signature(two_process=True)
        )
        if record.get("local_signature") != runtime or record.get("runtime_signature") != runtime:
            log("Pair record is not adoptable: missing or incompatible local settings")
            return None
        result = _healthy_pair_url(record, root)
        if result is None:
            log("Pair record is not adoptable: stale identities or unavailable health")
        return result
    except (
        click.ClickException,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        psutil.Error,
        httpx.HTTPError,
    ):
        log("Pair record is not adoptable: invalid record")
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
            record = _read(self.record)
            if record.get("stopping") and _process(record.get("parent", {})):
                raise click.ClickException(
                    "The two-process server is stopping; wait for shutdown to finish."
                ) from None
            if record.get("signature") not in (None, self.signature):
                raise click.ClickException(
                    "A two-process server is already running with different settings. "
                    "Stop it with `omnigent server stop` before starting another."
                ) from None
            raise click.ClickException(
                "The two-process server is already running or starting."
            ) from None
        old = _read(self.record)
        grace = recorded_shutdown_grace(old)
        try:
            _reject_live_legacy([old.get("parent", {}), *old.get("children", [])])
            terminate_recorded(old.get("children", []), grace_s=grace if grace is not None else 10)
            for name in ("plane-session.sock", "plane-project.sock"):
                (self.root / name).unlink(missing_ok=True)
        except BaseException:
            self._lock.close()
            raise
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
        self._write(value)

    def _write(self, value: dict[str, Any]) -> None:
        temporary = self.record.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
        temporary.replace(self.record)

    def mark_stopping(self) -> None:
        record = _read(self.record)
        if record.get("parent", {}).get("pid") == os.getpid():
            self._write({**record, "ready": False, "stopping": True})

    def __exit__(self, *_exc: object) -> None:
        try:
            record = _read(self.record)
            _reject_live_legacy(record.get("children", []))
            if not any(_process(entry) for entry in record.get("children", [])):
                self.record.unlink(missing_ok=True)
                for name in ("plane-session.sock", "plane-project.sock"):
                    (self.root / name).unlink(missing_ok=True)
        finally:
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


class _ChildExit(SystemExit):
    """Carry a child's outcome through the pair's shared cleanup."""


def _wait_ready(
    children: list[subprocess.Popen[bytes]], client: httpx.Client, stop_signals: list[int]
) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if stop_signals:
            raise _ChildExit(0)
        for child in children:
            if child.poll() is not None:
                click.echo(
                    f"Server plane exited during startup (status {child.returncode}).", err=True
                )
                raise _ChildExit(child.returncode)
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


def recorded_shutdown_grace(record: dict[str, Any]) -> float | None:
    """Read the optional pair budget without changing the fallback for older records."""
    grace = record.get("shutdown_grace_s")
    if isinstance(grace, (int, float)) and not isinstance(grace, bool):
        if math.isfinite(grace) and grace >= 0:
            return float(grace)
    return None


def _wait_recorded(entries: list[dict[str, Any]], timeout: float) -> list[psutil.Process]:
    """Wait using fresh boot-relative identities, rather than cached wall-clock identities."""
    deadline = time.monotonic() + timeout
    while True:
        alive = [process for entry in entries if (process := _process(entry)) is not None]
        remaining = deadline - time.monotonic()
        if not alive or remaining <= 0:
            return alive
        psutil.wait_procs(alive, timeout=min(0.1, remaining))


def terminate_recorded(entries: list[dict[str, Any]], *, grace_s: float) -> None:
    """Terminate, wait and escalate only processes whose recorded identities still match."""
    _reject_live_legacy(entries)
    processes = [process for entry in entries if (process := _process(entry)) is not None]
    for process in processes:
        with contextlib.suppress(psutil.Error):
            process.terminate()
    alive = _wait_recorded(entries, grace_s)
    for process in alive:
        with contextlib.suppress(psutil.Error):
            process.kill()
    remaining = _wait_recorded(entries, PAIR_REAP_S)
    if remaining:
        raise PairSurvivors([process.pid for process in remaining])


def clear_stopped_record(root: Path, record: dict[str, Any]) -> None:
    """Exclude a new startup while removing the stopped pair's own files."""
    import fcntl

    descriptor = os.open(root / "plane-pair.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "w"):
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if _read(root / "plane-pair.json") == record:
            (root / "plane-pair.json").unlink(missing_ok=True)
            for name in ("plane-session.sock", "plane-project.sock"):
                (root / name).unlink(missing_ok=True)


def stop_recorded_pair(root: Path, pid: int, *, managed_signature: str | None) -> bool:
    """Clean up a recorded pair; claim managed stop only for its saved registration."""
    record = _read(root / "plane-pair.json")
    grace = recorded_shutdown_grace(record)
    parent_entry = record.get("parent")
    if not isinstance(parent_entry, dict) or parent_entry.get("pid") != pid:
        return False
    managed_pair = bool(managed_signature) and managed_signature == record.get("local_signature")
    _reject_live_legacy([parent_entry, *record.get("children", [])])
    if grace is None:
        if _process(parent_entry) is None and psutil.pid_exists(pid):
            raise click.ClickException(
                "Cannot verify the recorded supervisor; refusing to signal it."
            )
        return False
    parent = _process(parent_entry)
    if parent is None:
        started = _proc.process_create_time(pid)
        # A matching zombie is dead; a different start stamp means PID reuse.
        if started is not None and started != parent_entry.get("started"):
            _logger.warning(
                "Skipping reused supervisor PID %s; checking its recorded children", pid
            )
        if started is None and psutil.pid_exists(pid):
            _logger.warning(
                "Skipping unverifiable supervisor PID %s; checking its recorded children", pid
            )
    # Keep the snapshot: the supervisor can remove its record while stop is waiting.
    if parent is not None:
        with contextlib.suppress(psutil.Error):
            parent.terminate()
        _wait_recorded([parent_entry], grace + PAIR_REAP_S + PAIR_STOP_MARGIN_S)
    try:
        terminate_recorded(record.get("children", []), grace_s=grace if parent is None else 0)
    except PairSurvivors as exc:
        exc.managed_pair = managed_pair
        raise
    if parent is not None and (parent := _process(parent_entry)) is not None:
        with contextlib.suppress(psutil.Error):
            parent.kill()
        _wait_recorded([parent_entry], PAIR_REAP_S)
    clear_stopped_record(root, record)
    return managed_pair


def stop_untracked_pair(root: Path) -> int | None:
    """Stop an identified local pair even when its managed pidfile has been lost."""
    record = _read(root / "plane-pair.json")
    entry = record.get("parent", {})
    if not record.get("local_signature") or not isinstance(entry, dict):
        return None
    _reject_live_legacy([entry, *record.get("children", [])])
    parent = _process(entry)
    children = [process for child in record.get("children", []) if (process := _process(child))]
    if parent is not None:
        with contextlib.suppress(psutil.Error):
            if not any(child.ppid() == parent.pid for child in children):
                return None
    elif not children:
        return None
    pid = entry.get("pid")
    return (
        pid
        if isinstance(pid, int)
        and stop_recorded_pair(root, pid, managed_signature=record.get("local_signature"))
        else None
    )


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
    outcome: int | None = None
    validate_socket_paths(lease.root)
    lease.shutdown_grace_s = shutdown_grace(shutdown_drain_s)
    lease.local = canonical or os.environ.get("OMNIGENT_PLANE_LOCAL_PAIR") == "1"
    read_fd, write_fd = os.pipe()
    # Not a threading.Event: a signal arriving while wait() holds its lock would deadlock.
    stop_signals: list[int] = []
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, lambda received, _: stop_signals.append(received))
    env = {
        **os.environ,
        TOKEN: secrets.token_hex(32),
        INTERNAL_SOCKET: str(lease.root / "plane-session.sock"),
        PROJECT_SOCKET: str(lease.root / "plane-project.sock"),
        PARENT_FD: str(read_fd),
    }
    env.pop(PUBLIC_FD, None)
    url = f"http://{format_host_port(host, port)}"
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
                    _wait_ready(children, client, stop_signals)
            else:
                with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
                    _wait_ready(children, client, stop_signals)
        lease.write(children, url, ready=True)
        if canonical:
            from omnigent.host.local_server import register_local_server

            register_local_server(port, two_process=True)
        click.echo(f"Two-process server ready at {url}")
        while not stop_signals:
            for plane, child in zip(("project", "session"), children, strict=True):
                if child.poll() is not None:
                    click.echo(
                        f"The {plane} plane exited (status {child.returncode}); "
                        "stopping the server pair.",
                        err=True,
                    )
                    raise _ChildExit(child.returncode)
            time.sleep(0.1)
    except _ChildExit as exc:
        assert isinstance(exc.code, int)
        outcome = exc.code
    finally:
        with contextlib.suppress(OSError):
            lease.mark_stopping()
        os.close(write_fd)
        os.close(read_fd)
        # Both children share deadlines, including time for application lifespan cleanup.
        started = time.monotonic()
        terminate_deadline = started + lease.shutdown_grace_s
        reap_deadline = terminate_deadline + PAIR_REAP_S
        for child in children:
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    child.terminate()
        for child in children:
            try:
                child.wait(timeout=max(0, terminate_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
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
    if outcome is not None:
        if outcome < 0:
            # Remove our record before mirroring the child's terminating signal.
            lease.__exit__()
            signum = -outcome
            if signum != signal.SIGKILL:
                signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            raise SystemExit(128 + signum)
        raise SystemExit(outcome)
