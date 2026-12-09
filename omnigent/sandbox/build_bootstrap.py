"""Standalone trusted builder setup. No application path invokes this module yet."""

from __future__ import annotations

import ctypes
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


def _call(name: str, *arguments: object) -> None:
    library = ctypes.CDLL(None, use_errno=True)
    if getattr(library, name)(*arguments) != 0:
        error = ctypes.get_errno()
        raise OSError(error, name + ": " + os.strerror(error))


class _Header(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint), ("pid", ctypes.c_int)]


class _Capability(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint),
        ("permitted", ctypes.c_uint),
        ("inheritable", ctypes.c_uint),
    ]


def _restrict_capabilities(kept: set[int]) -> None:
    last = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
    for capability in range(last + 1):
        if capability not in kept:
            _call("prctl", 24, capability, 0, 0, 0)  # PR_CAPBSET_DROP
    _call("prctl", 47, 4, 0, 0, 0)  # PR_CAP_AMBIENT_CLEAR_ALL
    data = (_Capability * 2)()
    for capability in kept:
        data[capability // 32].effective |= 1 << (capability % 32)
        data[capability // 32].permitted |= 1 << (capability % 32)
    _call("capset", ctypes.byref(_Header(0x20080522, 0)), ctypes.byref(data))
    _call("prctl", 38, 1, 0, 0, 0)  # PR_SET_NO_NEW_PRIVS


def drop_agent_capabilities() -> None:
    """The later agent launcher must call this before admitting any agent code."""
    _restrict_capabilities(set())


def network_identity() -> list[int]:
    info = os.stat("/proc/self/ns/net")
    return [info.st_dev, info.st_ino]


def require_network(actual: list[int], agent: list[int], runner: list[int]) -> None:
    if actual != agent or actual == runner:
        raise ValueError("Builder does not share the isolated agent network")


def mapping_count(text: str) -> int:
    count = 0
    for row in text.splitlines():
        inside, _, length = map(int, row.split())
        if inside != count or length <= 0:
            raise ValueError("Builder requires contiguous subordinate ID mappings")
        count += length
    if count < 2:
        raise ValueError("Builder requires an identity separate from the agent")
    return count


def builder_mapping(count: int) -> str:
    if count < 2:
        raise ValueError("Builder requires a separate mapped identity")
    return f"0 1 {count - 1}\n{count - 1} 0 1\n"


def _configuration(path: Path, owner: int) -> dict:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != owner
            or info.st_nlink != 1
            or info.st_mode & 0o022
        ):
            raise ValueError("Bootstrap requires its protected runner configuration")
        return json.load(stream)


def rootless_launch(config: dict, config_path: Path) -> tuple[list[str], dict[str, str]]:
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": config["rootless_state"],
        "LISTEN_PID": str(os.getpid()),
        "LISTEN_FDS": "1",
    }
    command = [
        config["tools"]["rootlesskit"],
        "--net=none",
        "--port-driver=none",
        "--subid-source=static",
        "--state-dir",
        config["rootless_state"],
        "--",
        config["python"],
        "-I",
        "-S",
        str(Path(__file__)),
        "mapped",
        str(config_path),
    ]
    return command, environment


def _rootless(config: dict, descriptor: int, config_path: Path) -> None:
    if descriptor != 3:
        os.dup2(descriptor, 3)
        os.close(descriptor)
    os.set_inheritable(3, True)
    command, environment = rootless_launch(config, config_path)
    binary = command[0]
    descriptor = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        os.execve(descriptor, command, environment)
    finally:
        os.close(descriptor)


def _mapped(config: dict) -> None:
    if os.getuid() != 0 or network_identity() == config["runner_network"]:
        raise ValueError("RootlessKit did not establish its isolated mapping/network")
    root = Path(config["root"])
    try:
        for directory in (root, root / "templates", root / "state", root / "ipc"):
            os.chown(directory, 1, 1)
        for entry in (root / "templates").iterdir():
            os.chown(entry, 1, 1)
        command = config["view_command"]
        # Keep the mapping alive for cleanup even if bwrap or daemon startup fails.
        completed = subprocess.run(
            command,
            env={"PATH": "/usr/bin:/bin"},
            cwd=config["rootless_state"],
            pass_fds=(3,),
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if completed.returncode:
            raise RuntimeError("Trusted builder setup failed")
    finally:
        # This is still inside RootlessKit's full subordinate-ID mapping.
        shutil.rmtree(root)


def publish_endpoint(root: Path, uid: int, gid: int) -> None:
    ipc, endpoint = root / "ipc", root / "ipc" / "buildkitd.sock"
    if not stat.S_ISSOCK(endpoint.lstat().st_mode):
        raise ValueError("Build engine did not create a Unix socket")
    endpoint.chmod(0o600)
    os.chown(endpoint, uid, gid)
    ipc.chmod(0o711)
    root.chmod(0o711)


def _builder(config: dict, control: socket.socket, count: int) -> None:
    root, state, ipc = (
        Path(config["root"]),
        Path(config["root"]) / "state",
        Path(config["root"]) / "ipc",
    )
    _call("mount", None, b"/", None, 16384 | 262144, None)  # recursive private mounts
    _call("mount", b"proc", b"/proc", b"proc", 2 | 4 | 8, None)
    require_network(network_identity(), config["agent_network"], config["runner_network"])
    if os.getuid() != 0:
        raise ValueError("Builder did not enter its separate rootless identity")
    environment = {
        "PATH": str(Path(config["tools"]["buildkitd"]).parent) + ":/usr/bin:/bin",
        "HOME": str(state),
        "TMPDIR": str(state),
        "XDG_RUNTIME_DIR": str(state),
        **config["proxy_environment"],
    }
    with (state / "daemon.log").open("wb") as log:
        process = subprocess.Popen(
            [config["tools"]["buildkitd"], "--config", str(root / "templates" / "daemon.toml")],
            cwd=state,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
        )
    try:
        deadline = time.monotonic() + 30
        endpoint = ipc / "buildkitd.sock"
        while not endpoint.exists():
            if process.poll() is not None:
                raise RuntimeError("Build engine exited during startup")
            if time.monotonic() >= deadline:
                raise TimeoutError("Build engine did not create its socket")
            if select.select([control], [], [], 0.05)[0]:
                raise RuntimeError("Builder owner left during startup")
        publish_endpoint(root, count - 1, count - 1)
        control.send(b"ready")
        pidfd = os.pidfd_open(process.pid)
        try:
            select.select([control, pidfd], [], [])
        finally:
            os.close(pidfd)
    finally:
        # PID 1 is excluded; every other process is inside this private namespace.
        os.kill(-1, signal.SIGKILL)
        process.wait()


def _child(config: dict, control: socket.socket, count: int) -> None:
    header, capabilities = _Header(0x20080522, 0), (_Capability * 2)()
    _call("capget", ctypes.byref(header), ctypes.byref(capabilities))
    _call("prctl", 8, 1, 0, 0, 0)  # PR_SET_KEEPCAPS across the trusted UID change
    os.setgroups([])
    os.setresgid(1, 1, 1)
    os.setresuid(1, 1, 1)
    _call("capset", ctypes.byref(header), ctypes.byref(capabilities))
    _call("unshare", 0x10000000)  # CLONE_NEWUSER, owned by outer UID 1
    control.send(b"map")
    if control.recv(16) != b"mapped":
        raise RuntimeError("Builder UID mapping was not admitted")
    _call("unshare", 0x20000000 | 0x20000)  # CLONE_NEWPID | CLONE_NEWNS
    process = os.fork()
    if process:
        control.send(f"pid:{process}".encode())
        control.close()
        _, status = os.waitpid(process, 0)
        os._exit(os.waitstatus_to_exitcode(status))
    if control.recv(16) != b"admit":
        raise RuntimeError("Builder PID namespace was not admitted")
    _builder(config, control, count)


def _supervise(config: dict, owner: socket.socket) -> None:
    root = Path(config["root"])
    config["agent_network"] = network_identity()
    require_network(config["agent_network"], config["agent_network"], config["runner_network"])
    count = min(
        mapping_count(Path("/proc/self/uid_map").read_text()),
        mapping_count(Path("/proc/self/gid_map").read_text()),
    )
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    process = os.fork()
    if not process:
        parent.close()
        owner.close()
        try:
            _child(config, child, count)
        finally:
            os._exit(125)
    child.close()
    builder_pidfd = -1
    try:
        parent.settimeout(30)
        if parent.recv(16) != b"map":
            raise RuntimeError("Builder did not request its UID mapping")
        proc = Path(f"/proc/{process}")
        (proc / "setgroups").write_text("deny")
        for name in ("uid_map", "gid_map"):
            (proc / name).write_text(builder_mapping(count))
        parent.send(b"mapped")
        message = parent.recv(64)
        if not message.startswith(b"pid:"):
            raise RuntimeError("Builder did not report its PID namespace init")
        builder_pidfd = os.pidfd_open(int(message[4:]))
        parent.send(b"admit")
        if parent.recv(16) != b"ready":
            raise RuntimeError("Build engine did not become ready")
        _call("prctl", 4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
        _restrict_capabilities({5})  # Only CAP_KILL remains for the owned builder.
        descriptor = os.open("/proc/self/ns/net", os.O_RDONLY | os.O_CLOEXEC)
        try:
            owner.sendmsg(
                [
                    json.dumps(
                        {
                            "network": config["agent_network"],
                            "socket": str(root / "ipc" / "buildkitd.sock"),
                        }
                    ).encode()
                ],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptor.to_bytes(4, sys.byteorder))],
            )
        finally:
            os.close(descriptor)
        select.select([owner, builder_pidfd], [], [])
    finally:
        parent.close()
        if builder_pidfd >= 0:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(builder_pidfd, signal.SIGKILL)
            os.close(builder_pidfd)
        with suppress(ProcessLookupError):
            os.kill(process, signal.SIGKILL)
        os.waitpid(process, 0)


def main() -> None:
    mode, path = sys.argv[1:3]
    config_path = Path(path)
    config = _configuration(
        config_path, os.getuid() if mode == "rootless" else 0 if mode == "mapped" else 1
    )
    if mode == "rootless":
        _rootless(config, int(sys.argv[3]), config_path)
    elif mode == "mapped":
        _mapped(config)
    elif mode == "supervise":
        with socket.socket(fileno=3) as owner:
            if owner.family != socket.AF_UNIX or owner.type != socket.SOCK_SEQPACKET:
                raise ValueError("Builder control requires a private packet socket")
            _supervise(config, owner)
    else:
        raise ValueError("Unknown trusted bootstrap stage")


if __name__ == "__main__":
    main()
