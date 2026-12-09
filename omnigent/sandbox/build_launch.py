"""Prepare the trusted builder launch; no sandbox activation calls this module."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox import build_bootstrap, build_oci_guard
from omnigent.sandbox.build_policy import daemon_configuration, payload_seccomp
from omnigent.sandbox.build_tool_download import FilteredReleaseSource
from omnigent.sandbox.build_tools import prepare_tool_cache

_SYSTEM_PATH = "/usr/bin:/bin"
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


def trusted_path(path: Path, write_grants: tuple[Path, ...]) -> Path:
    resolved = path.resolve(strict=True)
    if any(
        resolved == grant.resolve() or grant.resolve() in resolved.parents
        for grant in write_grants
    ):
        raise ValueError("Trusted builder inputs overlap an agent write grant")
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
    for name in ("templates", "state", "ipc"):
        (root / name).mkdir(mode=0o700)
    return root / "templates"


def proxy_environment(values: dict[str, str]) -> dict[str, str]:
    if set(values) - _PROXY_KEYS or any("\0" in value for value in values.values()):
        raise ValueError("Builder environment accepts only explicit egress-handle values")
    return dict(values)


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
    _process: subprocess.Popen | None = field(default=None, init=False)
    _used: bool = field(default=False, init=False)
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
                        stderr=subprocess.PIPE,
                        pass_fds=(self.child_control.fileno(),),
                        start_new_session=True,
                    )
                finally:
                    self.child_control.close()
                return self._ready()
            except BaseException:
                self.close()
                raise

    def _ready(self) -> dict:
        self.control.settimeout(30)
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
            if len(descriptors) != 1:
                raise RuntimeError("Builder did not provide its network namespace")
            actual = os.fstat(descriptors[0])
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        if not message or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise RuntimeError("Trusted builder startup failed")
        credentials = [
            data
            for level, kind, data in ancillary
            if level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS
        ]
        if len(credentials) != 1:
            raise RuntimeError("Builder did not provide kernel peer credentials")
        process, uid, _ = struct.unpack("3i", credentials[0])
        if uid != os.getuid():
            raise RuntimeError("Builder supervisor has an unexpected identity")
        ready = json.loads(message)
        if ready["network"] != [actual.st_dev, actual.st_ino]:
            raise RuntimeError("Builder reported the wrong network namespace")
        if ready["network"] == build_bootstrap.network_identity():
            raise RuntimeError("Builder is still in the runner's network namespace")
        if ready["socket"] != str(self.root / "ipc" / "buildkitd.sock"):
            raise RuntimeError("Builder reported a foreign socket")
        ready["supervisor"] = process
        return ready

    def close(self) -> None:
        self.control.close()
        self.child_control.close()
        if self._process is not None:
            self._process.wait(timeout=30)
            if self._process.stderr is not None:
                self._process.stderr.close()
        for path in (self.root, self.rootless_state):
            if path.exists():
                shutil.rmtree(path)


def builder_view(
    policy: SandboxPolicy, cwd: Path, root: Path, tools: Path, interpreter: Path, bwrap: Path
) -> list[str]:
    view = BwrapSandboxBackend().wrap_launcher_argv(
        [
            str(interpreter),
            "-I",
            "-S",
            str(root / "templates" / "bootstrap.py"),
            "supervise",
            str(root / "templates" / "bootstrap.json"),
        ],
        replace(policy, bind_host_proc=False),
        cwd,
        chdir=root / "state",
    )
    if view[0] != "bwrap" or "--unshare-net" not in view or "--unshare-user" in view:
        raise ValueError("Build engine requires its existing isolated network and user mapping")
    view[0] = str(bwrap)
    index = view.index("--")
    view[index:index] = [
        "--preserve-fds",
        "1",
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
    egress_environment: dict[str, str],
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
    environment = proxy_environment(egress_environment)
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
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    try:
        rootless_state.mkdir(mode=0o700)
        templates = builder_directories(root)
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
                    "runc": str(tools / "buildkit-runc"),
                    "limits": agent_limits(),
                    "seccomp": payload_seccomp(),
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
        view = builder_view(policy, cwd, root, tools, interpreter, bwrap)
        config_path.write_text(
            json.dumps(
                {
                    "root": str(root),
                    "rootless_state": str(rootless_state),
                    "python": str(interpreter),
                    "runner_network": build_bootstrap.network_identity(),
                    "view_command": view,
                    "proxy_environment": environment,
                    "tools": {
                        name: str(tools / name)
                        for name in ("rootlesskit", "buildkitd", "buildkit-runc")
                    },
                }
            )
        )
        for entry in templates.iterdir():
            entry.chmod(0o500 if entry.suffix == ".py" else 0o400)
        command = (
            str(interpreter),
            "-I",
            "-S",
            str(bootstrap),
            "rootless",
            str(config_path),
            str(child.fileno()),
        )
        return PreparedBuilder(root, rootless_state, command, parent, child)
    except BaseException:
        parent.close()
        child.close()
        shutil.rmtree(root)
        shutil.rmtree(rootless_state, ignore_errors=True)
        raise
