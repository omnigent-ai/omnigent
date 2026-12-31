"""Standalone trusted builder setup. No application path invokes this module yet."""

from __future__ import annotations

import base64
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
import threading
import time
from contextlib import suppress
from pathlib import Path

_RELAY_HEAD_LIMIT = 65536
_RELAY_CONNECTION_LIMIT = 64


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


def require_loopback_only(devices: str) -> None:
    """Refuse any interface besides loopback, so the relay is the only way out."""
    if {line.partition(":")[0].strip() for line in devices.splitlines()[2:]} != {"lo"}:
        raise ValueError("Builder network has an interface besides loopback")


def _forward(
    source: socket.socket, target: socket.socket, *, ends_connection: bool = False
) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
        if not ends_connection:
            return
    except OSError:
        pass
    # A failure, or the upstream finishing, ends both directions so the opposite pump wakes.
    for side in (source, target):
        with suppress(OSError):
            side.shutdown(socket.SHUT_RDWR)


def _relay_connection(client: socket.socket, endpoint: str, authorization: bytes) -> None:
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(30)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk or len(head) + len(chunk) > _RELAY_HEAD_LIMIT:
                return
            head += chunk
        header, _, rest = head.partition(b"\r\n\r\n")
        line, *fields = header.split(b"\r\n")
        # Build processes hold only the tokenless URL; this relay alone adds the token.
        kept = [field for field in fields if not field.lower().startswith(b"proxy-authorization:")]
        client.settimeout(None)
        upstream.connect(endpoint)
        upstream.sendall(
            b"\r\n".join([line, *kept, b"Proxy-Authorization: " + authorization])
            + b"\r\n\r\n"
            + rest
        )
        reply = threading.Thread(
            target=_forward, args=(upstream, client), kwargs={"ends_connection": True}, daemon=True
        )
        reply.start()
        _forward(client, upstream)
        reply.join()
    except OSError:
        pass
    finally:
        upstream.close()
        client.close()


def start_egress_relay(port: int, endpoint: str, token: str) -> socket.socket:
    """Forward the builder's loopback proxy port to the parent's authenticated endpoint."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", port))
        listener.listen(_RELAY_CONNECTION_LIMIT)
    except BaseException:
        listener.close()
        raise
    authorization = b"Basic " + base64.b64encode(f"omnigent:{token}".encode())

    # Each connection holds a thread and two sockets, so wait for a free slot before accepting.
    slots = threading.BoundedSemaphore(_RELAY_CONNECTION_LIMIT)

    def serve(client: socket.socket) -> None:
        try:
            _relay_connection(client, endpoint, authorization)
        finally:
            slots.release()

    def accept() -> None:
        while True:
            slots.acquire()
            try:
                client, _ = listener.accept()
            except OSError:
                slots.release()
                return
            threading.Thread(target=serve, args=(client,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return listener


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
    return f"0 1 {count - 1}\n"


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


def send_descriptor(channel: socket.socket, message: dict, descriptor: int) -> None:
    channel.sendmsg(
        [json.dumps(message).encode()],
        [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptor.to_bytes(4, sys.byteorder))],
    )


def _mapped(config: dict) -> None:
    if os.getuid() != 0 or network_identity() == config["runner_network"]:
        raise ValueError("RootlessKit did not establish its isolated mapping/network")
    root, process = Path(config["root"]), None
    try:
        for directory in (root, root / "templates", root / "tools", root / "state", root / "ipc"):
            os.chown(directory, 1, 1, follow_symlinks=False)
        for directory in (root / "templates", root / "tools"):
            for entry in directory.iterdir():
                os.chown(entry, 1, 1, follow_symlinks=False)
        info, writer = socket.socketpair()
        with info, writer:
            command = list(config["view_command"])
            command[1:1] = ["--info-fd", str(writer.fileno())]
            process = subprocess.Popen(
                command,
                env={"PATH": "/usr/bin:/bin"},
                cwd=config["rootless_state"],
                pass_fds=(3, writer.fileno()),
                stdin=subprocess.DEVNULL,
            )
            writer.close()
            info.settimeout(30)
            with info.makefile("rb") as stream:
                metadata = json.loads(stream.read(4097))
            pid = metadata["child-pid"]
            if type(pid) is not int or pid <= 0:
                raise ValueError("Bubblewrap did not record a valid child PID")
            descriptor = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
            try:
                actual = os.fstat(descriptor)
                if metadata.get("net-namespace") != actual.st_ino:
                    raise ValueError("Bubblewrap network identity changed")
                with socket.socket(fileno=os.dup(3)) as owner:
                    send_descriptor(
                        owner,
                        {
                            "network": [actual.st_dev, actual.st_ino],
                            "socket": str(root / "ipc" / "buildkitd.sock"),
                        },
                        descriptor,
                    )
            finally:
                os.close(descriptor)
        if process.wait():
            raise RuntimeError("Trusted builder setup failed")
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
        # Keep the outer subordinate-ID mapping alive through cleanup.
        shutil.rmtree(root)


def publish_endpoint(root: Path) -> None:
    endpoint = root / "ipc" / "buildkitd.sock"
    if not stat.S_ISSOCK(endpoint.lstat().st_mode):
        raise ValueError("Build engine did not create a Unix socket")
    endpoint.chmod(0o600)


def _builder(config: dict, control: socket.socket) -> None:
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
        publish_endpoint(root)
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


def _child(config: dict, control: socket.socket) -> None:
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
    _builder(config, control)


def _connect_when_listening(endpoint: Path, exit_pidfd: int) -> socket.socket:
    """Connect once the daemon listens; a bound but not yet listening socket refuses."""
    deadline = time.monotonic() + 30
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Build engine did not start listening on its socket")
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Each attempt is bounded by the time left, so retries never exceed the deadline.
        connection.settimeout(remaining)
        try:
            connection.connect(str(endpoint))
        except (ConnectionRefusedError, FileNotFoundError):
            connection.close()
        except BaseException:
            connection.close()
            raise
        else:
            return connection
        if select.select([exit_pidfd], [], [], 0.05)[0]:
            raise RuntimeError("Build engine exited during startup")


def _supervise(config: dict, owner: socket.socket) -> None:
    root = Path(config["root"])
    owner.settimeout(30)
    config["agent_network"] = json.loads(owner.recv(1024))["network"]
    require_network(network_identity(), config["agent_network"], config["runner_network"])
    require_loopback_only(Path("/proc/self/net/dev").read_text())
    owner.settimeout(None)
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
            _child(config, child)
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
        with _connect_when_listening(root / "ipc" / "buildkitd.sock", builder_pidfd) as connection:
            connection.setblocking(True)
            _call("prctl", 4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
            _restrict_capabilities({5})  # CAP_KILL only, for the owned builder.
            # Read after the fork so the builder never holds the token, and after the
            # capability drop because relay threads inherit this thread's capabilities.
            owner.settimeout(30)
            token = json.loads(owner.recv(1024))["proxy_token"]
            owner.settimeout(None)
            if type(token) is not str or not token:
                raise ValueError("Builder requires its egress endpoint token")
            start_egress_relay(config["egress"]["port"], config["egress"]["socket"], token)
            send_descriptor(
                owner,
                {
                    "network": config["agent_network"],
                    "socket": str(root / "ipc" / "buildkitd.sock"),
                },
                connection.fileno(),
            )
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
