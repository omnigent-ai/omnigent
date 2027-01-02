"""Prepare the trusted builder launch; no sandbox activation calls this module."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from omnigent.inner.bwrap_sandbox import _BIND_FLAGS, BwrapSandboxBackend
from omnigent.inner.egress.controller import EgressProxyHandle
from omnigent.inner.sandbox import (
    SandboxPolicy,
    _interpreter_startup_entries,
    _launcher_path_variants,
    _validate_trusted_hardlink_aliases,
)
from omnigent.sandbox import build_bootstrap, build_oci_guard
from omnigent.sandbox.build_egress import BuildEgressGrant, start_build_egress
from omnigent.sandbox.build_policy import daemon_configuration, payload_seccomp
from omnigent.sandbox.build_tool_download import FilteredReleaseSource
from omnigent.sandbox.build_tools import PINNED_RELEASES, _write, acquire_lock, prepare_tool_cache

logger = logging.getLogger(__name__)

_SYSTEM_PATH = "/usr/bin:/bin"
_HELPER_EXIT_TIMEOUT_SECONDS = 30
_HELPER_TERMINATE_TIMEOUT_SECONDS = 5
_CLEANUP_TIMEOUT_SECONDS = 120
_SWEEP_ENTRY_LIMIT = 128
_SWEEP_BUILDER_LIMIT = 4
_SWEEP_REMOVAL_LIMIT = 256
_SWEEP_SECONDS = 5
_SWEEP_CACHE_LIMIT = 16


@dataclass
class _SweepDiscovery:
    identity: os.stat_result
    entries: Iterator[os.DirEntry[str]] | None = None
    pending: dict[str, None] = field(default_factory=dict)
    resources: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)

    def close(self) -> None:
        self.resources.close()
        self.entries = None


_SWEEP_DISCOVERY: dict[Path, _SweepDiscovery] = {}
_SESSION_LOCK = "session.lock"
# Runs as the mapping's root, which owns every subordinate-owned file the builder wrote.
_REMOVE_MAPPED = (
    "import os, shutil, sys\n"
    "if os.getuid() != 0:\n"
    "    raise SystemExit('Cleanup did not enter the builder mapping')\n"
    "shutil.rmtree(sys.argv[1])\n"
)
_PROXY_KEYS = {
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
}


def refuse_write_grants(path: Path, write_grants: tuple[Path, ...]) -> None:
    resolved = path.resolve()
    if any(
        resolved == grant.resolve()
        or grant.resolve() in resolved.parents
        or resolved in grant.resolve().parents
        for grant in write_grants
    ):
        raise ValueError("Trusted builder inputs overlap an agent write grant")


def interpreter_locations() -> set[str]:
    """Return the import locations and shared libpython file that agents must not write."""
    import_paths = sysconfig.get_paths()
    locations = {
        *(import_paths[name] for name in ("stdlib", "platstdlib", "purelib", "platlib")),
        sysconfig.get_config_var("DESTSHARED"),
        *(entry for entry in sys.path if entry.endswith(".zip")),
    }
    if sysconfig.get_config_var("Py_ENABLE_SHARED"):
        # The loader maps this library before Python's own checks run.
        locations.add(
            os.path.join(
                sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("INSTSONAME")
            )
        )
    locations.update(str(path) for path in _interpreter_files())
    if sys.platform.startswith("linux"):
        for line in Path("/proc/self/maps").read_text().splitlines():
            fields = line.split(maxsplit=5)
            if len(fields) == 6 and fields[4] != "0" and fields[5].startswith("/"):
                location = fields[5].removesuffix(" (deleted)").replace("\\040", " ")
                locations.update((location, str(Path(location).resolve())))
    return {location for location in locations if location}


def _interpreter_files() -> set[Path]:
    """Return the executable and the startup config it reads before isolation."""
    files: set[Path] = set()
    for executable in _launcher_path_variants(Path(sys.executable)):
        files.add(executable)
        files.update(_interpreter_startup_entries(executable))
    return files


def trusted_path(path: Path, write_grants: tuple[Path, ...]) -> Path:
    resolved = path.resolve(strict=True)
    refuse_write_grants(resolved, write_grants)
    root_owner = Path("/").stat().st_uid
    for entry in (resolved, *resolved.parents):
        info = entry.stat()
        if info.st_uid not in {root_owner, os.getuid()} or info.st_mode & 0o022:
            if not (
                entry == Path("/tmp") and info.st_uid == root_owner and info.st_mode & stat.S_ISVTX
            ):
                raise ValueError("Builder input has an unsafe owner or writable ancestor")
    return resolved


def mapping_helper(path: Path, grants: tuple[Path, ...]) -> Path:
    helper = trusted_path(path, grants)
    info = helper.stat()
    if info.st_uid != 0 or not info.st_mode & stat.S_ISUID:
        raise ValueError("Build engine requires the host's existing setuid mapping helpers")
    return helper


def builder_directories(root: Path) -> Path:
    for name in ("templates", "tools", "state", "ipc"):
        (root / name).mkdir(mode=0o700)
    return root / "templates"


def _open_directory(path: Path) -> int:
    """Open a runner-owned directory without following a symlink at *path*."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    if os.fstat(descriptor).st_uid != os.getuid():
        os.close(descriptor)
        raise PermissionError(f"Builder state directory {path} is not runner-owned")
    return descriptor


def create_state_directory(path: Path) -> int:
    """Create a fresh private directory and hold a session lock inside it.

    rootlesskit locks the directory itself while it runs, so the session lock is a file.

    :param path: Directory to create; any existing entry there, a symlink included,
        fails with :class:`FileExistsError` and is left untouched.
    :returns: Descriptor of the held lock that marks the session as live.
    """
    import fcntl  # Unix-only; the module still imports on Windows.

    os.mkdir(path, 0o700)
    try:
        directory = _open_directory(path)
        try:
            if stat.S_IMODE(os.fstat(directory).st_mode) & 0o077:
                raise ValueError("Builder state directory is not private")
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            lock = os.open(_SESSION_LOCK, flags, 0o600, dir_fd=directory)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(lock)
                raise
            return lock
        finally:
            os.close(directory)
    except BaseException:
        # Only this call made the directory, so only this call removes it; a symlink stays.
        shutil.rmtree(path, ignore_errors=True)
        raise


def _live_or_locked(state: Path) -> list[int] | None:
    """Lock a stale builder's state, or return ``None`` while its session or helper lives."""
    import fcntl  # Unix-only; the module still imports on Windows.

    directory = _open_directory(state)
    held = [directory]
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.suppress(FileNotFoundError):
            held.append(
                os.open(_SESSION_LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            )
            fcntl.flock(held[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        return held
    except BlockingIOError:
        for descriptor in held:
            os.close(descriptor)
        return None
    except BaseException:
        for descriptor in held:
            os.close(descriptor)
        raise


@contextlib.contextmanager
def _cache_lock(cache_root: Path):
    """Serialize sweeps with state-directory creation, so no sweep sees an unlocked new one."""
    descriptor = os.open(cache_root / ".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        acquire_lock(descriptor)
        yield
    finally:
        os.close(descriptor)


def remove_mapped(
    rootlesskit: Path,
    interpreter: Path,
    scratch: Path,
    target: Path,
    *,
    timeout: float = _CLEANUP_TIMEOUT_SECONDS,
) -> None:
    """Re-enter the subordinate-ID mapping to remove *target*, which the runner cannot.

    :param rootlesskit: Verified rootlesskit from the tool cache.
    :param interpreter: Trusted interpreter that runs the removal.
    :param scratch: Existing private directory for this run's rootlesskit state.
    :param target: Builder root, possibly owned by subordinate IDs.
    :raises OSError: When the mapped removal does not succeed.
    """
    command = [
        str(rootlesskit),
        "--net=none",
        "--port-driver=none",
        "--subid-source=static",
        "--state-dir",
        str(scratch / "rootlesskit"),
        "--",
        str(interpreter),
        "-I",
        "-S",
        "-c",
        _REMOVE_MAPPED,
        str(target),
    ]
    try:
        subprocess.run(
            command,
            env={"PATH": _SYSTEM_PATH},
            cwd=scratch,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except subprocess.SubprocessError as error:
        detail = getattr(error, "stderr", b"") or b""
        raise OSError(
            f"Builder cleanup could not remove {target}: {detail[-300:].decode(errors='replace')}"
        ) from error


def _sweep_tree(path: Path, deadline: float, remaining: list[int]) -> None:
    """Incrementally remove a tree without following links or exceeding a sweep's work budget."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def remove_contents(directory: int) -> None:
        with os.scandir(directory) as entries:
            while remaining[0] > 0:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Builder sweep work budget exhausted")
                entry = next(entries, None)
                if entry is None:
                    return
                remaining[0] -= 1
                if entry.is_dir(follow_symlinks=False):
                    child = os.open(entry.name, flags, dir_fd=directory)
                    try:
                        if remaining[0] == 0 and directory != root_directory:
                            # Lift the unfinished subtree so the next bounded descent gets farther.
                            os.rename(
                                entry.name,
                                ".sweep-" + secrets.token_hex(16),
                                src_dir_fd=directory,
                                dst_dir_fd=root_directory,
                            )
                            raise TimeoutError("Builder sweep work budget exhausted")
                        try:
                            remove_contents(child)
                        except TimeoutError:
                            if time.monotonic() < deadline:
                                with contextlib.suppress(OSError):
                                    os.rmdir(entry.name, dir_fd=directory)
                            raise
                    finally:
                        os.close(child)
                    os.rmdir(entry.name, dir_fd=directory)
                else:
                    os.unlink(entry.name, dir_fd=directory)
            raise TimeoutError("Builder sweep work budget exhausted")

    root_directory = os.open(path, flags)
    try:
        remove_contents(root_directory)
        os.rmdir(path)
    finally:
        os.close(root_directory)


def _sweep_candidates(cache_root: Path, deadline: float) -> list[str]:
    """Resume discovery and inspect queued names before newly discovered candidates."""
    for root, discovery in list(_SWEEP_DISCOVERY.items()):
        if time.monotonic() >= deadline:
            return []
        try:
            unchanged = os.path.samestat(root.lstat(), discovery.identity)
        except OSError:
            unchanged = False
        if not unchanged:
            discovery.close()
            del _SWEEP_DISCOVERY[root]
    if cache_root not in _SWEEP_DISCOVERY:
        if len(_SWEEP_DISCOVERY) >= _SWEEP_CACHE_LIMIT:
            _SWEEP_DISCOVERY.pop(next(iter(_SWEEP_DISCOVERY))).close()
        _SWEEP_DISCOVERY[cache_root] = _SweepDiscovery(cache_root.lstat())
    discovery = _SWEEP_DISCOVERY[cache_root]
    if discovery.entries is None and not discovery.pending:
        descriptor = os.open(
            cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        try:
            if not os.path.samestat(os.fstat(descriptor), discovery.identity):
                raise OSError(f"Builder cache changed: {cache_root}")
            discovery.entries = discovery.resources.enter_context(os.scandir(descriptor))
        finally:
            os.close(descriptor)
    bases: set[str] = set()
    for _ in range(_SWEEP_ENTRY_LIMIT):
        if (
            discovery.entries is None
            or len(discovery.pending) + len(bases) >= _SWEEP_ENTRY_LIMIT
            or time.monotonic() >= deadline
        ):
            break
        entry = next(discovery.entries, None)
        if entry is None:
            discovery.close()
            break
        if entry.name.startswith((".builder-", ".cleanup-")):
            base = entry.name.removesuffix("-rootless").removesuffix("-egress")
            if base not in discovery.pending:
                bases.add(base)
    discovery.pending.update(dict.fromkeys(sorted(bases)))
    candidates = list(discovery.pending)[:_SWEEP_BUILDER_LIMIT]
    for base in candidates:
        del discovery.pending[base]
    return candidates


def _remove_root(
    root: Path,
    cleanup: tuple[Path, Path] | None,
    scratch_parent: Path,
    *,
    deadline: float | None = None,
    remaining: list[int] | None = None,
) -> None:
    """Remove a builder root the runner owns, else through the mapping that owns it."""
    if not os.path.lexists(root):
        return
    if root.is_symlink():
        raise OSError(f"Refusing symlinked builder state: {root}")
    try:
        if deadline is not None and remaining is not None:
            _sweep_tree(root, deadline, remaining)
        else:
            shutil.rmtree(root)
        return
    except TimeoutError:
        raise
    except OSError:
        if cleanup is None:
            raise
    if scratch_parent.is_symlink():
        raise OSError(f"Refusing symlinked builder state: {scratch_parent}")
    # The sweep removes a stale one of these, since only sweeps create them in the cache root.
    scratch = Path(tempfile.mkdtemp(prefix=".cleanup-", dir=scratch_parent))
    try:
        timeout = _CLEANUP_TIMEOUT_SECONDS if deadline is None else deadline - time.monotonic()
        if timeout <= 0:
            raise TimeoutError("Builder sweep deadline expired")
        remove_mapped(*cleanup, scratch, root, timeout=timeout)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def sweep_stale_builders(cache_root: Path, cleanup: tuple[Path, Path]) -> None:
    """Remove builders left by sessions that died, even from SIGKILL, before a new one starts.

    A live session holds its ``-rootless`` lock, so only unlocked builders are removed.
    The caller holds the cache lock. Failures are logged; the next start retries them.

    :param cache_root: Verified tool-cache directory that holds builder state.
    :param cleanup: ``(rootlesskit, interpreter)`` for the mapped removal.
    """
    deadline = time.monotonic() + _SWEEP_SECONDS
    remaining = [_SWEEP_REMOVAL_LIMIT]
    for base in _sweep_candidates(cache_root, deadline):
        if time.monotonic() >= deadline:
            break
        state = cache_root / (base + "-rootless")
        held: list[int] | None = []
        try:
            if os.path.lexists(state):
                held = _live_or_locked(state)
                if held is None:
                    continue
            _remove_root(
                cache_root / base, cleanup, cache_root, deadline=deadline, remaining=remaining
            )
            for path in (cache_root / (base + "-egress"), state):
                if path.is_symlink():
                    raise OSError(f"Refusing symlinked builder state: {path}")
                if path.is_dir():
                    _sweep_tree(path, deadline, remaining)
        except OSError as error:
            logger.warning("Could not remove stale builder %s: %s", base, error)
        finally:
            for descriptor in held or ():
                os.close(descriptor)


def proxy_environment(values: dict[str, str]) -> dict[str, str]:
    if set(values) - _PROXY_KEYS or any("\0" in value for value in values.values()):
        raise ValueError("Builder environment accepts only explicit egress-handle values")
    return dict(values)


def relay_environment(port: int, ca: Path) -> dict[str, str]:
    """Tokenless proxy settings; the trusted relay adds the endpoint's authentication."""
    url = f"http://127.0.0.1:{port}"
    return proxy_environment({"HTTP_PROXY": url, "HTTPS_PROXY": url, "SSL_CERT_FILE": str(ca)})


def agent_limits() -> list[dict[str, int | str]]:
    import resource

    names = [
        "AS",
        "CORE",
        "CPU",
        "DATA",
        "FSIZE",
        "LOCKS",
        "MEMLOCK",
        "MSGQUEUE",
        "NICE",
        "NOFILE",
        "NPROC",
        "RSS",
        "RTPRIO",
        "RTTIME",
        "SIGPENDING",
        "STACK",
    ]
    result = []
    for suffix in names:
        name = "RLIMIT_" + suffix
        if hasattr(resource, name):
            soft, hard = resource.getrlimit(getattr(resource, name))
            result.append(
                {
                    "type": name,
                    "soft": (1 << 64) - 1 if soft == resource.RLIM_INFINITY else soft,
                    "hard": (1 << 64) - 1 if hard == resource.RLIM_INFINITY else hard,
                }
            )
    return result


@dataclass
class PreparedBuilder:
    root: Path
    rootless_state: Path
    command: tuple[str, ...]
    control: socket.socket
    child_control: socket.socket
    # The builder's own endpoint; its token reaches only the supervisor's relay.
    egress: EgressProxyHandle | None = None
    # Lock on the -rootless directory, held while the session lives; sweeps skip it.
    state_lock: int | None = None
    # (rootlesskit, interpreter) to remove subordinate-owned state through the mapping.
    cleanup: tuple[Path, Path] | None = None
    _process: subprocess.Popen | None = field(default=None, init=False)
    _used: bool = field(default=False, init=False)
    _connection_fd: int | None = field(default=None, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def start(self) -> dict:
        with self._lock:
            if self._used:
                raise RuntimeError("A builder launch cannot be repeated or shared")
            self._used = True
            try:
                try:
                    self._process = subprocess.Popen(
                        self.command,
                        env={"PATH": _SYSTEM_PATH},
                        cwd=self.rootless_state,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        pass_fds=(self.child_control.fileno(),),
                        start_new_session=True,
                    )
                finally:
                    self.child_control.close()
                return self._ready()
            except BaseException as startup_error:
                for error in self._release():
                    startup_error.add_note(f"Builder cleanup also failed: {error}")
                raise

    def _packet(self) -> tuple[dict, int, int]:
        message, ancillary, flags, _ = self.control.recvmsg(
            4096, socket.CMSG_SPACE(12) + socket.CMSG_SPACE(4), socket.MSG_CMSG_CLOEXEC
        )
        descriptors = [
            descriptor
            for level, kind, data in ancillary
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS
            for descriptor in struct.unpack(f"{len(data) // 4}i", data)
        ]
        try:
            credentials = [
                data
                for level, kind, data in ancillary
                if level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS
            ]
            if (
                not message
                or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                or len(descriptors) != 1
                or len(credentials) != 1
            ):
                raise RuntimeError("Trusted builder startup failed")
            pid, uid, _ = struct.unpack("3i", credentials[0])
            if uid != os.getuid():
                raise RuntimeError("Unexpected bootstrap identity")
            return json.loads(message), descriptors[0], pid
        except BaseException:
            for descriptor in descriptors:
                os.close(descriptor)
            raise

    def _ready(self) -> dict:
        import fcntl  # Unix-only; the module still imports on Windows.

        self.control.settimeout(30)
        record, descriptor, _ = self._packet()
        try:
            if fcntl.ioctl(descriptor, 0xB703) != 0x40000000:  # NS_GET_NSTYPE / CLONE_NEWNET
                raise RuntimeError("Bootstrap did not pass a network namespace")
            actual = os.fstat(descriptor)
            build_bootstrap.require_network(
                record["network"],
                [actual.st_dev, actual.st_ino],
                build_bootstrap.network_identity(),
            )
        finally:
            os.close(descriptor)
        if self.egress is None or not self.egress.auth_token:
            raise RuntimeError("Builder has no authenticated egress endpoint")
        self.control.send(json.dumps({"network": record["network"]}).encode())
        # A separate message, read by the supervisor only after it forks the builder.
        self.control.send(json.dumps({"proxy_token": self.egress.auth_token}).encode())
        ready, self._connection_fd, pid = self._packet()
        if (
            ready != record
            or ready["socket"] != str(self.root / "ipc" / "buildkitd.sock")
            or not stat.S_ISSOCK(os.fstat(self._connection_fd).st_mode)
        ):
            raise RuntimeError("Builder did not return the admitted private socket")
        return {**ready, "supervisor": pid, "connection_fd": self._connection_fd}

    def close(self) -> None:
        errors = self._release()
        if errors:
            raise errors[0]

    def _release(self) -> list[Exception]:
        """Release every resource, attempting each state removal even after one fails."""
        errors: list[Exception] = []
        for control in (self.control, self.child_control):
            with _cleanup_step(errors):
                control.close()
        if self._connection_fd is not None:
            with _cleanup_step(errors):
                os.close(self._connection_fd)
            self._connection_fd = None
        if self._process is not None:
            with _cleanup_step(errors):
                _reap_helper(self._process)
            if self._process.stderr is not None:
                with _cleanup_step(errors):
                    self._process.stderr.close()
        if self.egress is not None:
            with _cleanup_step(errors):
                self.egress.stop()
        # Mapped removal needs the rootless state as scratch, so remove that state last.
        with _cleanup_step(errors):
            _remove_root(self.root, self.cleanup, self.rootless_state)
        if self.egress is not None:
            with _cleanup_step(errors):
                _remove_root(self.egress.socket_path.parent, None, self.rootless_state)
        with _cleanup_step(errors):
            if os.path.lexists(self.rootless_state):
                _remove_state(self.rootless_state)
        if self.state_lock is not None:
            with _cleanup_step(errors):
                os.close(self.state_lock)
            self.state_lock = None
        return errors


@contextlib.contextmanager
def _cleanup_step(errors: list[Exception]):
    try:
        yield
    except Exception as error:
        errors.append(error)
        logger.exception("Builder cleanup failed: %s", error)


def _remove_state(path: Path) -> None:
    """Remove a session's state under its directory lock, so no sweep reclaims it midway."""
    directory = _open_directory(path)
    try:
        acquire_lock(directory)
        shutil.rmtree(path)
    finally:
        os.close(directory)


def _reap_helper(process: subprocess.Popen) -> None:
    """Give the helper a chance to exit, then terminate, kill and reap it."""
    try:
        process.wait(timeout=_HELPER_EXIT_TIMEOUT_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    process.terminate()
    try:
        process.wait(timeout=_HELPER_TERMINATE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # The helper leads its own session, so this also reaches the processes it spawned.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def builder_view(
    policy: SandboxPolicy,
    cwd: Path,
    root: Path,
    tools: Path,
    interpreter: Path,
    bwrap: Path,
    egress: Path,
) -> list[str]:
    # The agent's own brokers, including a Claude role's model-credential relay, stay
    # unreachable: the view drops their routes and masks their sockets.
    agent_sockets = [
        Path(path)
        for path in (
            policy.egress_socket_path,
            policy.git_ssh_socket_path,
            policy.tcp_egress_socket_path,
        )
        if path is not None
    ]
    view_policy = replace(
        policy,
        bind_host_proc=False,
        allow_network=False,
        egress_relay_port=None,
        egress_socket_path=None,
        git_ssh_socket_path=None,
        tcp_egress=None,
        tcp_egress_socket_path=None,
        tcp_egress_hosts_path=None,
        tcp_egress_loopback_bindings=None,
        deny_unix_socket_paths=[*(policy.deny_unix_socket_paths or []), *agent_sockets],
    )
    view = BwrapSandboxBackend().wrap_launcher_argv(
        [
            str(interpreter),
            "-I",
            "-S",
            str(root / "templates" / "bootstrap.py"),
            "supervise",
            str(root / "templates" / "bootstrap.json"),
        ],
        view_policy,
        cwd,
        chdir=root / "state",
    )
    if view[0] != "bwrap" or "--unshare-net" not in view or "--unshare-user" in view:
        raise ValueError("Build engine requires its existing isolated network and user mapping")
    view[0] = str(bwrap)
    index = view.index("--")
    view[index:index] = [
        "--cap-add",
        "ALL",
        "--bind",
        str(root),
        str(root),
        "--ro-bind",
        str(root / "templates"),
        str(root / "templates"),
        "--ro-bind",
        str(tools),
        str(tools),
        "--ro-bind",
        str(egress),
        str(egress),
        "--tmpfs",
        str(root.with_name(root.name + "-rootless")),
    ]
    # Bwrap creates missing mount parents as 0700 for the runner, which the builder's
    # subordinate identity cannot search; open the ones no bind covers to traversal.
    index = view.index("--")
    mounts = [
        Path(view[position + 2]) for position in range(index) if view[position] in _BIND_FLAGS
    ]
    view[index:index] = [
        argument
        for parent in (Path("/etc"), *root.parents[:-1])
        if not any(parent == mount or mount in parent.parents for mount in mounts)
        for argument in ("--chmod", "0711", str(parent))
    ]
    return view


def prepare_builder(
    cache_root: Path,
    source: FilteredReleaseSource,
    policy: SandboxPolicy,
    cwd: Path,
    *,
    egress: BuildEgressGrant,
    snapshotter: str,
) -> PreparedBuilder:
    """Use only runner-owned tools, source and arguments before agent admission."""
    if (
        not sys.platform.startswith("linux")
        or not policy.active
        or policy.backend_type != "linux_bwrap"
    ):
        raise ValueError("Build engine requires an active Linux Bubblewrap sandbox")
    grants = (*policy.write_roots, *policy.write_files)
    # Grant refusals run first so they are the reason reported; trusted_path checks ancestry.
    locations = interpreter_locations()
    for location in locations:
        refuse_write_grants(Path(location), grants)
    # Pathname checks miss hard links, so reuse the launcher's inode-aware validation.
    _validate_trusted_hardlink_aliases(
        policy, _interpreter_files(), {Path(location) for location in locations}
    )
    interpreter = trusted_path(Path(sys.executable), grants)
    bwrap = trusted_path(
        Path(shutil.which("bwrap", path=_SYSTEM_PATH) or "/missing-bwrap"), grants
    )
    for name in ("newuidmap", "newgidmap"):
        mapping_helper(Path(shutil.which(name, path=_SYSTEM_PATH) or "/missing-uidmap"), grants)
    bootstrap_source = trusted_path(Path(build_bootstrap.__file__), grants).read_bytes()
    guard_source = trusted_path(Path(build_oci_guard.__file__), grants).read_bytes()
    trusted_path(Path("/usr/bin/env"), grants)
    tools = prepare_tool_cache(cache_root, source, write_paths=grants)
    cleanup = (tools / "rootlesskit", interpreter)
    with _cache_lock(cache_root):
        sweep_stale_builders(cache_root, cleanup)
        root = Path(tempfile.mkdtemp(prefix=".builder-", dir=cache_root))
        rootless_state = root.with_name(root.name + "-rootless")
        try:
            state_lock = create_state_directory(rootless_state)
        except BaseException:
            shutil.rmtree(root)
            raise
    endpoint = root.with_name(root.name + "-egress")
    # Cleanup removes only what this preparation made, never an entry found in place.
    created = [root, rootless_state]
    parent = child = handle = None
    try:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        templates = builder_directories(root)
        endpoint.mkdir(mode=0o700)
        created.insert(1, endpoint)
        handle = start_build_egress(egress, endpoint)
        # The builder trusts a read-only copy of the parent's CA, never the agent's copy.
        ca = templates / "ca.pem"
        ca.write_bytes(trusted_path(handle.ca_bundle_path, grants).read_bytes())
        environment = relay_environment(handle.relay_port, ca)
        for tool in PINNED_RELEASES[0].files:
            target = root / "tools" / tool.name
            with (tools / tool.name).open("rb") as stream:
                _write(stream, target, tool.size, tool.sha256, time.monotonic() + 600)
            target.chmod(0o500)
        bootstrap = templates / "bootstrap.py"
        guard = templates / "guard.py"
        bootstrap.write_bytes(bootstrap_source)
        guard.write_bytes(
            ("#!/usr/bin/env -S " + shlex.quote(str(interpreter)) + " -I -S\n").encode()
            + guard_source
        )
        (templates / "policy.json").write_text(
            json.dumps(
                {
                    "state": str(root / "state"),
                    "runc": str(root / "tools" / "buildkit-runc"),
                    "limits": agent_limits(),
                    "seccomp": payload_seccomp(),
                    "egress": {"proxy": environment["HTTPS_PROXY"], "ca": str(ca)},
                }
            )
        )
        (templates / "daemon.toml").write_text(
            daemon_configuration(
                root / "state",
                root / "ipc" / "buildkitd.sock",
                guard,
                snapshotter,
            )
        )
        config_path = templates / "bootstrap.json"
        view = builder_view(policy, cwd, root, root / "tools", interpreter, bwrap, endpoint)
        config_path.write_text(
            json.dumps(
                {
                    "root": str(root),
                    "rootless_state": str(rootless_state),
                    "python": str(interpreter),
                    "runner_network": build_bootstrap.network_identity(),
                    "view_command": view,
                    "proxy_environment": environment,
                    "egress": {"socket": str(handle.socket_path), "port": handle.relay_port},
                    "tools": {
                        "rootlesskit": str(tools / "rootlesskit"),
                        **{
                            tool.name: str(root / "tools" / tool.name)
                            for tool in PINNED_RELEASES[0].files
                        },
                    },
                }
            )
        )
        for entry in templates.iterdir():
            entry.chmod(0o500 if entry.suffix == ".py" else 0o444 if entry == ca else 0o400)
        command = (
            str(interpreter),
            "-I",
            "-S",
            str(bootstrap),
            "rootless",
            str(config_path),
            str(child.fileno()),
        )
        return PreparedBuilder(
            root,
            rootless_state,
            command,
            parent,
            child,
            egress=handle,
            state_lock=state_lock,
            cleanup=cleanup,
        )
    except BaseException as preparation_error:
        errors: list[Exception] = []
        for control in (parent, child):
            with _cleanup_step(errors):
                if control is not None:
                    control.close()
        with _cleanup_step(errors):
            if handle is not None:
                handle.stop()
        for path in created:
            with _cleanup_step(errors):
                if path == rootless_state and os.path.lexists(path):
                    _remove_state(path)
                else:
                    _remove_root(path, None, rootless_state)
        with _cleanup_step(errors):
            os.close(state_lock)
        for error in errors:
            preparation_error.add_note(f"Builder cleanup also failed: {error}")
        raise
