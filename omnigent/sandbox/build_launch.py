"""Prepare the trusted builder launch; no sandbox activation calls this module."""

from __future__ import annotations

import contextlib
import json
import os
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
from dataclasses import dataclass, field, replace
from pathlib import Path

from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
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
from omnigent.sandbox.build_tools import PINNED_RELEASES, _write, prepare_tool_cache

_SYSTEM_PATH = "/usr/bin:/bin"
_HELPER_EXIT_TIMEOUT_SECONDS = 30
_HELPER_TERMINATE_TIMEOUT_SECONDS = 5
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
        import fcntl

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

    def _release(self) -> list[OSError]:
        """Release every resource, attempting each state removal even after one fails."""
        self.control.close()
        self.child_control.close()
        if self._connection_fd is not None:
            os.close(self._connection_fd)
            self._connection_fd = None
        errors: list[OSError] = []
        paths = [self.root, self.rootless_state]
        try:
            if self._process is not None:
                _reap_helper(self._process)
        finally:
            if self._process is not None and self._process.stderr is not None:
                self._process.stderr.close()
            if self.egress is not None:
                self.egress.stop()
                paths.append(self.egress.socket_path.parent)
            for path in paths:
                try:
                    if path.exists():
                        shutil.rmtree(path)
                except OSError as error:
                    errors.append(error)
        return errors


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
    root = Path(tempfile.mkdtemp(prefix=".builder-", dir=cache_root))
    rootless_state = root.with_name(root.name + "-rootless")
    endpoint = root.with_name(root.name + "-egress")
    parent = child = handle = None
    try:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        rootless_state.mkdir(mode=0o700)
        templates = builder_directories(root)
        endpoint.mkdir(mode=0o700)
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
        return PreparedBuilder(root, rootless_state, command, parent, child, egress=handle)
    except BaseException as preparation_error:
        for control in (parent, child):
            if control is not None:
                control.close()
        if handle is not None:
            handle.stop()
        for path in (root, rootless_state, endpoint):
            try:
                if path.exists():
                    shutil.rmtree(path)
            except OSError as error:
                preparation_error.add_note(f"Builder cleanup also failed: {error}")
        raise
