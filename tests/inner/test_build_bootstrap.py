"""Guard the dormant bootstrap's trust, identity, network and failure-cleanup contracts."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import tomllib
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.inner.credential_proxy import CredentialRewriteRule
from omnigent.inner.egress.controller import start_egress_proxy
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox import build_bootstrap, build_launch
from omnigent.sandbox.build_bootstrap import (
    _configuration,
    _connect_when_listening,
    builder_mapping,
    mapping_count,
    publish_endpoint,
    require_loopback_only,
    require_network,
    rootless_launch,
    send_descriptor,
    start_egress_relay,
)
from omnigent.sandbox.build_egress import BuildEgressGrant, start_build_egress
from omnigent.sandbox.build_launch import (
    PreparedBuilder,
    builder_directories,
    builder_view,
    create_state_directory,
    interpreter_locations,
    mapping_helper,
    prepare_builder,
    proxy_environment,
    refuse_write_grants,
    sweep_stale_builders,
    trusted_path,
)
from omnigent.sandbox.build_policy import daemon_configuration
from omnigent.sandbox.build_tool_download import FilteredReleaseSource
from omnigent.sandbox.build_tools import prepare_tool_cache
from omnigent.sandbox.docker_build import docker_build_diagnostics, inspect_build_host
from tests._helpers.egress_ca import prepare_isolated_egress_ca
from tests._helpers.polling import poll_until

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Bootstrap targets Linux")

# Ignores both the cooperative exit (closed control FD) and SIGTERM, so only SIGKILL stops it.
_STUCK_HELPER = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.close(int(sys.argv[1]))
time.sleep(600)
"""


# These security contracts catch unsafe launch inputs without creating namespaces locally.
@pytest.mark.parametrize(
    "case",
    [
        "trusted-bootstrap",
        "existing-helpers",
        "shared-library",
        "mapping-failure",
        "filtered-view",
        "agent-relay",
        "private-instance",
        "stuck-helper",
        "unremovable-state",
        "separate-uid",
        "net-mismatch",
    ],
)
def test_bootstrap_security(
    case: str, tmp_path: Path, builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {
        "tools": {"rootlesskit": "/verified/rootlesskit"},
        "python": "/usr/bin/python3",
        "rootless_state": "/private/rootless",
    }
    command, environment = rootless_launch(config, Path("/private/bootstrap.json"))
    daemon = tomllib.loads(
        daemon_configuration(
            Path("/private/state"),
            Path("/private/ipc/buildkitd.sock"),
            Path("/private/guard"),
            "native",
        )
    )
    if case == "trusted-bootstrap":
        monkeypatch.setenv("PYTHONPATH", str(tmp_path))
        monkeypatch.setenv("LD_PRELOAD", str(tmp_path / "evil.so"))
        monkeypatch.setenv("PATH", str(tmp_path))
        assert rootless_launch(config, Path("/private/bootstrap.json")) == (command, environment)
        assert command[0] == "/verified/rootlesskit"
        assert command[command.index("--") + 1 :][:3] == ["/usr/bin/python3", "-I", "-S"]
        assert set(environment) == {"PATH", "HOME", "LISTEN_PID", "LISTEN_FDS"}
        assert environment["PATH"] == "/usr/bin:/bin"
    elif case.startswith("existing-helpers"):
        assert "--subid-source=static" in command
        assert not any("setuid" in arg or "sudo" in arg for arg in command)
        with pytest.raises(ValueError, match="existing setuid"):
            mapping_helper(Path("/bin/false"), ())
    elif case == "shared-library":
        # The loader maps libpython before Python's own checks run, so its file must be refused.
        if not sysconfig.get_config_var("Py_ENABLE_SHARED"):
            pytest.skip("Interpreter is statically linked; there is no shared libpython file")
        libpython = Path(
            sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("INSTSONAME")
        ).resolve(strict=True)
        matching = [
            location
            for location in interpreter_locations()
            if Path(location).resolve() == libpython
        ]
        assert matching
        for location in matching:
            with pytest.raises(ValueError, match="write grant"):
                refuse_write_grants(Path(location), (libpython,))
        refuse_write_grants(libpython, (tmp_path / "workspace",))
    elif case == "mapping-failure":
        for mapping in ["0 1000 1\n", "1 1000 10\n", "0 1000 0\n"]:
            with pytest.raises(ValueError):
                mapping_count(mapping)
        with pytest.raises(ValueError):
            builder_mapping(1)
        assert daemon["worker"]["oci"]["noProcessSandbox"] is False
    elif case == "filtered-view":
        assert "--net=none" in command and "--port-driver=none" in command
        assert not any("slirp" in arg or "cni" in arg or "docker.sock" in arg for arg in command)
        policy = SandboxPolicy("linux_bwrap", True, None, [], [], False, bind_host_proc=True)
        view = builder_view(
            policy,
            tmp_path,
            tmp_path / "builder",
            tmp_path / "tools",
            Path(sys.executable),
            Path("/usr/bin/bwrap"),
            tmp_path / "builder-egress",
        )
        assert "--unshare-net" in view and "--unshare-pid" in view
        help_text = subprocess.run(
            ["/usr/bin/bwrap", "--help"], check=True, capture_output=True, text=True
        ).stdout
        assert all(arg in help_text for arg in view[: view.index("--")] if arg.startswith("--"))
        assert view[view.index("--proc") + 1] == "/proc"
        assert "--unshare-user" not in view
        assert all(
            view[index + 1 : index + 3] != ["/proc", "/proc"]
            for index, arg in enumerate(view[:-2])
            if arg == "--bind"
        )
        require_network([4, 5], [4, 5], [1, 2])
        assert proxy_environment({"HTTPS_PROXY": "http://127.0.0.1:8080"}) == {
            "HTTPS_PROXY": "http://127.0.0.1:8080"
        }
        with pytest.raises(ValueError):
            proxy_environment({"LD_PRELOAD": "/workspace/evil.so"})
    elif case == "agent-relay":
        # A Claude role's own relay socket carries model credentials; the build reaches
        # only its endpoint, even from an agent whose profile shares the host network.
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        agent_socket = scratch / ".egress.sock"
        policy = SandboxPolicy(
            "linux_bwrap",
            True,
            None,
            [scratch],
            [],
            True,
            bind_host_proc=True,
            egress_relay_port=40000,
            egress_socket_path=str(agent_socket),
        )
        endpoint = tmp_path / "builder-egress"
        view = builder_view(
            policy,
            tmp_path,
            tmp_path / "builder",
            tmp_path / "tools",
            Path(sys.executable),
            Path("/usr/bin/bwrap"),
            endpoint,
        )
        options = view[: view.index("--")]
        mounts = [options[index : index + 3] for index in range(len(options))]
        assert mounts.index(["--bind-try", str(scratch), str(scratch)]) < mounts.index(
            ["--bind-try", "/dev/null", str(agent_socket)]
        )
        assert ["--ro-bind", str(endpoint), str(endpoint)] in mounts
        assert "--unshare-net" in options
    elif case == "private-instance":
        # A real external helper failure must refuse admission and remove both roots.
        root, state = builder_root / "builder", builder_root / "rootless"
        root.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        templates = builder_directories(root)
        endpoint = root / "ipc" / "buildkitd.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(endpoint))
            publish_endpoint(root)
            assert endpoint.stat().st_mode & 0o777 == 0o600
            assert root.stat().st_mode & 0o777 == 0o700
            assert (root / "ipc").stat().st_mode & 0o777 == 0o700
            assert templates.stat().st_mode & 0o777 == 0o700
            assert (root / "state").stat().st_mode & 0o777 == 0o700
        (root / "state" / "partial").write_text("partial")
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        launch = PreparedBuilder(root, state, ("/bin/false",), parent, child)
        with pytest.raises(RuntimeError):
            launch.start()
        assert not root.exists() and not state.exists()
        assert parent.fileno() == child.fileno() == -1
        assert launch._process is not None and launch._process.stderr is None
        with pytest.raises(RuntimeError, match="repeated or shared"):
            launch.start()
    elif case == "stuck-helper":
        # A helper that ignores its exit request must still be killed, reaped and cleaned up.
        monkeypatch.setattr(build_launch, "_HELPER_EXIT_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(build_launch, "_HELPER_TERMINATE_TIMEOUT_SECONDS", 0.5)
        root, state = tmp_path / "builder", tmp_path / "rootless"
        root.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        command = (sys.executable, "-I", "-S", "-c", _STUCK_HELPER, str(child.fileno()))
        launch = PreparedBuilder(root, state, command, parent, child)
        with pytest.raises(RuntimeError, match="startup failed"):
            launch.start()
        assert not root.exists() and not state.exists()
        assert launch._process is not None and launch._process.stderr is None
        # SIGTERM is ignored, so a reaped return code of -SIGKILL proves the kill path ran.
        assert launch._process.returncode == -signal.SIGKILL
    elif case == "unremovable-state":
        # Subordinate-owned state the runner cannot traverse must not hide the startup error,
        # and the other state directory must still be removed.
        if os.geteuid() == 0:
            pytest.skip("Root can traverse a directory with mode 000")
        root, state = tmp_path / "builder", tmp_path / "rootless"
        root.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        locked = root / "state"
        locked.mkdir(mode=0o700)
        (locked / "partial").write_text("partial")
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        launch = PreparedBuilder(root, state, ("/bin/false",), parent, child)
        locked.chmod(0)
        try:
            with pytest.raises(RuntimeError, match="startup failed") as failure:
                launch.start()
            assert any("cleanup also failed" in note for note in failure.value.__notes__)
            assert not state.exists()
            assert root.exists()
        finally:
            locked.chmod(0o700)
    elif case == "separate-uid":
        # Distinct physical IDs plus capability removal are required; UID 0 stays the agent.
        for count in [2, 65537]:
            rows = [list(map(int, line.split())) for line in builder_mapping(count).splitlines()]
            assert rows == [[0, 1, count - 1]]
            assert all(outer > 0 for _, outer, _ in rows)
            assert mapping_count(f"0 1000 1\n1 100000 {count - 1}\n") == count
        path = tmp_path / "policy.json"
        path.write_text("{}")
        with pytest.raises(ValueError):
            _configuration(path, os.getuid() + 1)
    else:
        for actual, agent, runner in [([1, 2], [3, 4], [5, 6]), ([1, 2], [1, 2], [1, 2])]:
            with pytest.raises(ValueError, match="isolated agent network"):
                require_network(actual, agent, runner)
        # Any interface besides loopback would bypass the relay, so the listing is refused.
        header = "".join(Path("/proc/self/net/dev").read_text().splitlines(keepends=True)[:2])
        counters = " 0" * 16
        require_loopback_only(f"{header}    lo:{counters}\n")
        with pytest.raises(ValueError, match="besides loopback"):
            require_loopback_only(f"{header}    lo:{counters}\n  eth0:{counters}\n")
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        launch = PreparedBuilder(tmp_path / "builder", tmp_path / "rootless", (), parent, child)
        try:
            with (tmp_path / "not-a-namespace").open("wb") as fake_namespace:
                send_descriptor(child, {"network": [4, 5]}, fake_namespace.fileno())
            with pytest.raises(OSError):
                launch._ready()
        finally:
            launch.close()


def test_builder_relay_carries_the_agent_filter(
    tmp_path: Path, builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build clients hold a tokenless URL; the relay adds the endpoint's authentication."""
    with pytest.raises(ValueError, match="egress_rules"):
        BuildEgressGrant(())
    prepare_isolated_egress_ca(tmp_path / "ca", monkeypatch)
    seen: list[tuple[str, str | None]] = []

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    upstream = f"http://127.0.0.1:{server.server_address[1]}"
    grant = BuildEgressGrant(
        (f"GET 127.0.0.1:{server.server_address[1]}/allowed/**",),
        allow_private_destinations=True,
        credential_rewrites=(
            CredentialRewriteRule(host="127.0.0.1", scheme="bearer", real_secret="example-secret"),
        ),
    )
    endpoint = builder_root / "endpoint"
    endpoint.mkdir(mode=0o700)
    handle = start_build_egress(grant, endpoint)
    assert handle.auth_token
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        relay_port = probe.getsockname()[1]
    listener = start_egress_relay(relay_port, str(handle.socket_path), handle.auth_token)

    def status(path: str, headers: dict[str, str] | None = None) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", relay_port, timeout=10)
        try:
            connection.request(
                "GET", upstream + path, headers={"Connection": "close", **(headers or {})}
            )
            return connection.getresponse().status
        finally:
            connection.close()

    try:
        assert status("/allowed/layer") == 200
        # The relay drops a client's own proxy credential, so the endpoint sees only its token.
        forged = "Basic " + base64.b64encode(b"omnigent:wrong-token").decode()
        assert status("/allowed/layer", {"Proxy-Authorization": forged}) == 200
        assert status("/blocked") == 403
        with socket.socket(socket.AF_UNIX) as direct:
            direct.settimeout(10)
            direct.connect(str(handle.socket_path))
            direct.sendall(f"GET {upstream}/allowed/layer HTTP/1.1\r\n\r\n".encode())
            assert direct.recv(64).startswith(b"HTTP/1.1 407")
    finally:
        listener.close()
        handle.stop()
        server.shutdown()
        server.server_close()
    # The agent's rewrite reached the allowed requests; the blocked one never left the proxy.
    assert seen == [("/allowed/layer", "Bearer example-secret")] * 2


@pytest.mark.parametrize("case", ["upstream-resets", "upstream-finishes", "upload-denied"])
def test_relay_ends_both_directions_when_upstream_ends(
    case: str, builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the upstream is done, the relay must not keep waiting on an open build client."""
    endpoint = builder_root / "endpoint.sock"
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    upstream.bind(str(endpoint))
    upstream.listen(1)
    reply = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"
    denied = threading.Event()
    finished = threading.Event()

    if case == "upload-denied":
        connect = socket.socket.connect

        def connect_after_denial(connection: socket.socket, address) -> None:
            connect(connection, address)
            if address == str(endpoint):
                assert denied.wait(5)

        monkeypatch.setattr(socket.socket, "connect", connect_after_denial)

    def end_upstream() -> None:
        connection, _ = upstream.accept()
        with connection:
            if case == "upload-denied":
                connection.shutdown(socket.SHUT_RD)
                connection.sendall(reply)
                connection.shutdown(socket.SHUT_WR)
                denied.set()
                finished.wait(5)
                return
            if case == "upstream-resets":
                connection.recv(1)  # Closing with unread bytes resets the relay's side.
                return
            head = b""
            while b"\r\n\r\n" not in head:
                head += connection.recv(4096)
            connection.sendall(reply)

    threading.Thread(target=end_upstream, daemon=True).start()
    client, relay_side = socket.socketpair()
    relay = threading.Thread(
        target=build_bootstrap._relay_connection,
        args=(relay_side, str(endpoint), b"Basic example"),
        daemon=True,
    )
    try:
        relay.start()
        # The client keeps its write side open, so only the upstream's end can finish the relay.
        request = b"POST http://registry.example.com/blobs HTTP/1.1\r\n"
        if case != "upstream-finishes":
            request += b"Content-Length: 1000000\r\n\r\n" + b"x" * 100
        else:
            request += b"Content-Length: 0\r\n\r\n"
        client.sendall(request)
        client.settimeout(10)
        received = b""
        while chunk := client.recv(4096):
            received += chunk
        assert received == (b"" if case == "upstream-resets" else reply)
        relay.join(10)
        assert not relay.is_alive()
    finally:
        finished.set()
        client.close()
        upstream.close()


@pytest.mark.parametrize("failure", ["accept", "serve", "_forward"])
def test_relay_thread_start_failure_releases_resources(
    failure: str, builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = threading.Thread.start
    failed = threading.Event()

    def fail_once(thread: threading.Thread) -> None:
        if thread._target.__name__ == failure and not failed.is_set():
            failed.set()
            raise RuntimeError("thread allocation failed")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_once)
    monkeypatch.setattr(build_bootstrap, "_RELAY_CONNECTION_LIMIT", 1)
    with socket.socket(socket.AF_UNIX) as upstream:
        endpoint = str(builder_root / "endpoint.sock")
        upstream.bind(endpoint)
        upstream.listen(2)
        before = set(os.listdir("/proc/self/fd"))
        if failure == "accept":
            with pytest.raises(RuntimeError, match="thread allocation"):
                start_egress_relay(0, endpoint, "example-token")
            assert set(os.listdir("/proc/self/fd")) == before
            return
        listener = start_egress_relay(0, endpoint, "example-token")
        try:
            with socket.create_connection(listener.getsockname(), timeout=5) as first:
                if failure == "_forward":
                    first.sendall(b"GET http://example.com/ HTTP/1.1\r\n\r\n")
                    discarded, _ = upstream.accept()
                    discarded.close()
                assert first.recv(1024) == b""
            assert failed.is_set()
            with socket.create_connection(listener.getsockname(), timeout=5) as second:
                second.sendall(b"GET http://example.com/ HTTP/1.1\r\n\r\n")
                upstream.settimeout(5)
                connection, _ = upstream.accept()
                with connection:
                    connection.recv(4096)
                    connection.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    connection.shutdown(socket.SHUT_WR)
                    assert second.recv(1024).startswith(b"HTTP/1.1 403")
        finally:
            listener.close()


@pytest.mark.parametrize("case", ["header-deadline", "connect-timeout", "folded", "malformed"])
def test_relay_refuses_unbounded_or_ambiguous_headers(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, relay_side = socket.socketpair()
    reads: list[int] = []
    connections: list[float | None] = []
    receive = socket.socket.recv

    def trickle(connection: socket.socket, size: int) -> bytes:
        reads.append(size)
        return receive(connection, 1)

    def connect(connection: socket.socket, address) -> None:
        connections.append(connection.gettimeout())
        raise TimeoutError("upstream unavailable")

    monkeypatch.setattr(socket.socket, "connect", connect)
    if case == "header-deadline":
        monkeypatch.setattr(socket.socket, "recv", trickle)
        monkeypatch.setattr(
            build_bootstrap, "time", SimpleNamespace(monotonic=lambda: len(reads) * 15)
        )
    header = b"GET http://example.com/ HTTP/1.1\r\n"
    header += {
        "folded": b"Proxy-Authorization: forged\r\n continued\r\n",
        "malformed": b"Bad Header: value\r\n",
    }.get(case, b"")
    try:
        client.sendall(header + b"\r\n")
        build_bootstrap._relay_connection(relay_side, str(tmp_path / "proxy"), b"Basic trusted")
        if case == "connect-timeout":
            assert connections == [build_bootstrap._RELAY_CONNECT_SECONDS]
        else:
            assert not connections
        if case == "header-deadline":
            assert len(reads) == 2
    finally:
        client.close()


def test_relay_idle_deadline_resets_on_progress(
    builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_bootstrap, "_RELAY_IDLE_SECONDS", 0.2)
    endpoint = str(builder_root / "endpoint.sock")
    upstream = socket.socket(socket.AF_UNIX)
    upstream.bind(endpoint)
    upstream.listen(1)

    def echo() -> None:
        connection, _ = upstream.accept()
        with connection:
            head = b""
            while b"\r\n\r\n" not in head:
                head += connection.recv(4096)
            while data := connection.recv(4096):
                connection.sendall(data)

    server = threading.Thread(target=echo, daemon=True)
    server.start()
    client, relay_side = socket.socketpair()
    relay = threading.Thread(
        target=build_bootstrap._relay_connection,
        args=(relay_side, endpoint, b"Basic trusted"),
        daemon=True,
    )
    relay.start()
    try:
        client.settimeout(5)
        client.sendall(b"POST http://example.com/ HTTP/1.1\r\nContent-Length: 100\r\n\r\n")
        # Traffic in either direction keeps a stream alive beyond one idle interval.
        for _ in range(6):
            threading.Event().wait(0.05)
            client.sendall(b"x")
            assert client.recv(1) == b"x"
        assert client.recv(1) == b""
        relay.join(5)
        server.join(5)
        assert not relay.is_alive() and not server.is_alive()
    finally:
        client.close()
        upstream.close()


def test_relay_bounds_active_connections(
    builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full relay waits for a free slot before it serves another build connection."""
    monkeypatch.setattr(build_bootstrap, "_RELAY_CONNECTION_LIMIT", 1)
    endpoint = builder_root / "endpoint.sock"
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    upstream.bind(str(endpoint))
    upstream.listen(1)
    served = threading.Event()

    def answer() -> None:
        connection, _ = upstream.accept()
        with connection:
            served.set()
            # Closing before the request is read would break the relay's write.
            head = b""
            while b"\r\n\r\n" not in head:
                head += connection.recv(4096)
            connection.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=answer, daemon=True).start()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    listener = start_egress_relay(port, str(endpoint), "example-token")
    first = socket.create_connection(("127.0.0.1", port), timeout=10)
    second = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        # The first connection holds the only slot while its request head is incomplete.
        first.sendall(b"GET http://registry.example.com/ HTTP/1.1\r\n")
        second.sendall(b"GET http://registry.example.com/ HTTP/1.1\r\n\r\n")
        assert not served.wait(0.5)
        first.close()
        assert served.wait(10)
        assert second.recv(64).startswith(b"HTTP/1.1 403")
    finally:
        first.close()
        second.close()
        listener.close()
        upstream.close()


@pytest.fixture
def builder_root() -> Iterator[Path]:
    """Keep trusted inputs private and Unix socket paths short, regardless of pytest's root."""
    root = Path(tempfile.mkdtemp(prefix="builder-", dir="/tmp"))
    remove_tree = shutil.rmtree
    try:
        yield root
    finally:
        remove_tree(root)


@pytest.fixture
def copied_interpreter(builder_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run preparation from a copy of this interpreter whose ancestry is ours.

    pytest's tmp_path can sit under a group-writable directory on some runners, and
    trusted_path rejects that ancestry. /tmp is root-owned and sticky, so it is trusted.
    """
    executable = builder_root / "venv" / "bin" / "python"
    # Explicit 0700 keeps the ancestry trusted under any umask, such as CI's 002.
    (builder_root / "venv").mkdir(mode=0o700)
    executable.parent.mkdir(mode=0o700)
    shutil.copy2(sys.executable, executable)
    executable.chmod(0o700)
    # Point home at the copied binary's own install so it loads a matching stdlib.
    (builder_root / "venv" / "pyvenv.cfg").write_text(f"home = {Path(sys.base_prefix) / 'bin'}\n")
    monkeypatch.setattr(sys, "executable", str(executable))
    return executable


# Preparation must refuse each runtime input before it provisions any builder tool.
@pytest.mark.parametrize(
    "case",
    [
        "executable-directory",
        "executable-file",
        "import-directory",
        "import-module",
        "hardlink-write-root",
        "hardlink-write-file",
        "pyvenv-config",
        "pth-config",
        "mapped-library",
    ],
)
def test_preparation_refuses_runtime_inputs(
    case: str, copied_interpreter: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = copied_interpreter
    venv = executable.parent.parent
    # Hard links need the copy and the alias on one filesystem, so share its /tmp root.
    workspace = executable.parents[2] / "workspace"
    workspace.mkdir()
    roots: list[Path] = []
    files: list[Path] = []
    error: type[Exception] = ValueError
    message = "write grant"
    if case == "executable-directory":
        roots = [executable.parent]
    elif case == "executable-file":
        files = [executable]
    elif case == "import-directory":
        roots = [Path(sysconfig.get_path("stdlib"))]
    elif case == "import-module":
        files = [Path(os.__file__)]
    elif case == "hardlink-write-root":
        os.link(venv / "pyvenv.cfg", workspace / "alias.cfg")
        roots = [workspace]
        error, message = OSError, "hard-link alias"
    elif case == "hardlink-write-file":
        os.link(venv / "pyvenv.cfg", workspace / "alias.cfg")
        files = [workspace / "alias.cfg"]
        error, message = OSError, "hard-link alias"
    elif case == "pyvenv-config":
        files = [venv / "pyvenv.cfg"]
    elif case == "mapped-library":
        mapped = workspace / "libalternate.so"
        mapped.touch()
        alias = workspace / "libalias.so"
        alias.symlink_to(mapped)
        read = Path.read_text
        monkeypatch.setattr(
            Path,
            "read_text",
            lambda path, *args, **kwargs: (
                f"1-2 r-xp 0 00:01 123 {alias}\n"
                if str(path) == "/proc/self/maps"
                else read(path, *args, **kwargs)
            ),
        )
        assert {str(alias), str(mapped)} <= interpreter_locations()
        assert str(mapped) != str(
            Path(sysconfig.get_config_var("LIBDIR")) / sysconfig.get_config_var("INSTSONAME")
        )
        files = [alias]
    else:
        (executable.parent / "python._pth").write_text("\n")
        files = [executable.parent / "python._pth"]
    policy = SandboxPolicy("linux_bwrap", True, None, roots, files, False)
    with pytest.raises(error, match=message):
        prepare_builder(
            tmp_path / "cache",
            FilteredReleaseSource(tmp_path / "no-proxy", tmp_path / "no-ca"),
            policy,
            tmp_path,
            egress=BuildEgressGrant(("GET registry.example.com/**",)),
            snapshotter="native",
        )
    assert not (tmp_path / "cache").exists()


def _pidfd_open(pid: int) -> int:
    """Open a pidfd, calling the syscall directly where this interpreter lacks the wrapper."""
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    result = ctypes.CDLL(None, use_errno=True).syscall(434, pid, 0)  # SYS_pidfd_open
    if result < 0:
        raise OSError(ctypes.get_errno(), "pidfd_open failed")
    return result


# The socket path exists after bind() but refuses connections until listen(); startup must wait.
@pytest.mark.parametrize("case", ["listens-late", "daemon-exits", "deadline"])
def test_supervisor_connects_once_daemon_listens(
    case: str, builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if case == "deadline":
        clock = iter([0, 29, 29.75, 30])
        timeouts: list[float] = []
        closed: list[bool] = []

        class RefusingSocket:
            def settimeout(self, timeout: float) -> None:
                timeouts.append(timeout)

            def connect(self, path: str) -> None:
                raise ConnectionRefusedError

            def close(self) -> None:
                closed.append(True)

        monkeypatch.setattr(
            build_bootstrap, "time", SimpleNamespace(monotonic=lambda: next(clock))
        )
        monkeypatch.setattr(
            build_bootstrap,
            "socket",
            SimpleNamespace(
                AF_UNIX=socket.AF_UNIX,
                SOCK_STREAM=socket.SOCK_STREAM,
                socket=lambda *args: RefusingSocket(),
            ),
        )
        monkeypatch.setattr(
            build_bootstrap, "select", SimpleNamespace(select=lambda *args: ([], [], []))
        )
        with pytest.raises(TimeoutError, match="did not start listening"):
            _connect_when_listening(builder_root / "missing.sock", -1)
        assert timeouts == [1, 0.25]
        assert closed == [True, True]
        return
    endpoint = builder_root / "buildkitd.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(endpoint))
    if case == "listens-late":
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        timer = threading.Timer(0.3, listener.listen, args=(4,))
        timer.start()
        try:
            pidfd = _pidfd_open(process.pid)
            try:
                connection = _connect_when_listening(endpoint, pidfd)
                connection.close()
            finally:
                os.close(pidfd)
        finally:
            timer.join()
            process.kill()
            process.wait()
            listener.close()
    else:
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        time.sleep(0.5)  # Exit before connecting, but leave the zombie for pidfd_open.
        pidfd = _pidfd_open(process.pid)
        started = time.monotonic()
        try:
            with pytest.raises(RuntimeError, match="exited during startup"):
                _connect_when_listening(endpoint, pidfd)
            assert time.monotonic() - started < 5
        finally:
            os.close(pidfd)
            process.wait()
            listener.close()


# Refuse redirected or writable runner configuration before parsing any of its contents.
@pytest.mark.parametrize("case", ["safe", "symlink", "hardlink", "fifo", "writable", "grant"])
def test_bootstrap_input_files(case: str, tmp_path: Path) -> None:
    path = tmp_path / "bootstrap.json"
    path.write_text(json.dumps({"fixed": True}))
    if case == "symlink":
        original = path.with_suffix(".original")
        path.rename(original)
        path.symlink_to(original)
    elif case == "hardlink":
        os.link(path, path.with_suffix(".link"))
    elif case == "fifo":
        path.unlink()
        os.mkfifo(path)
    elif case == "writable":
        path.chmod(0o666)
    elif case == "grant":
        with pytest.raises(ValueError, match="write grant"):
            trusted_path(path, (tmp_path,))
        return
    if case == "safe":
        assert _configuration(path, os.getuid()) == {"fixed": True}
    else:
        with pytest.raises((ValueError, OSError)):
            _configuration(path, os.getuid())


@pytest.mark.parametrize(
    "case", ["socket-allocation", "removal-failure", "egress-stop-failure", "template-modes"]
)
def test_preparation_cleans_partial_resources(
    case: str,
    builder_root: Path,
    copied_interpreter: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = builder_root / "cache"
    cache.mkdir(mode=0o700)
    # The real tool cache leaves its lock, which preparation takes again.
    (cache / ".lock").touch(mode=0o600)
    monkeypatch.setattr(build_launch, "interpreter_locations", set)
    monkeypatch.setattr(build_launch, "_interpreter_files", set)
    if case != "template-modes":
        monkeypatch.setattr(build_launch, "trusted_path", lambda path, grants: path)
    monkeypatch.setattr(build_launch, "mapping_helper", lambda *args: None)
    monkeypatch.setattr(build_launch, "prepare_tool_cache", lambda *args, **kwargs: cache)
    original = OSError("preparation fault")
    sockets: list[socket.socket] = []
    prepared: list[PreparedBuilder] = []
    modes: dict[str, int] = {}
    socketpair = socket.socketpair

    def allocate(*args: int) -> tuple[socket.socket, ...]:
        if case == "socket-allocation":
            raise original
        pair = socketpair(*args)
        sockets.extend(pair)
        return pair

    def fail_preparation(root: Path) -> None:
        raise original

    remove = shutil.rmtree
    attempts: list[Path] = []
    swept: list[bool] = []

    def remove_state(path: Path) -> None:
        attempts.append(path)
        if case == "removal-failure" and not path.name.endswith("-rootless"):
            raise PermissionError("removal fault")
        if case == "socket-allocation" and path.name.endswith("-rootless") and not swept:
            swept.append(True)
            (path / "session.lock").unlink()
            sweep_stale_builders(cache, (cache / "rootlesskit", Path(sys.executable)))
            assert path.exists()
        remove(path)

    monkeypatch.setattr(build_launch.socket, "socketpair", allocate)
    if case in {"template-modes", "egress-stop-failure"}:
        from omnigent.inner.egress import ca

        monkeypatch.setattr(ca, "_DEFAULT_CACHE_DIR", str(builder_root / "ca"))
        monkeypatch.setattr(build_launch, "PINNED_RELEASES", (SimpleNamespace(files=()),))
        if case == "egress-stop-failure":
            chmod, join = Path.chmod, threading.Thread.join

            def fail_chmod(path: Path, *args, **kwargs) -> None:
                if path.name == "bootstrap.json":
                    raise original
                chmod(path, *args, **kwargs)

            def fail_stop(thread: threading.Thread, *args, **kwargs) -> None:
                join(thread, *args, **kwargs)
                if thread.name == "egress-proxy":
                    raise OSError("egress stop fault")

            monkeypatch.setattr(Path, "chmod", fail_chmod)
            monkeypatch.setattr(threading.Thread, "join", fail_stop)
    else:
        monkeypatch.setattr(build_launch, "builder_directories", fail_preparation)
    monkeypatch.setattr(build_launch.shutil, "rmtree", remove_state)
    policy = SandboxPolicy("linux_bwrap", True, None, [], [], False)
    with contextlib.ExitStack() as stack:
        if case != "template-modes":
            failure = stack.enter_context(pytest.raises(OSError, match="preparation fault"))
        launch = prepare_builder(
            cache,
            FilteredReleaseSource(tmp_path / "proxy", tmp_path / "ca", "release-token"),
            policy,
            tmp_path,
            egress=BuildEgressGrant(("GET registry.example.com/**",)),
            snapshotter="native",
        )
        prepared.append(launch)
        try:
            templates = launch.root / "templates"
            modes.update(
                (entry.name, entry.stat().st_mode & 0o777) for entry in templates.iterdir()
            )
            guard = templates / "guard.py"
            interpreter = trusted_path(Path(sys.executable), ())
            assert guard.read_text().splitlines()[0] == f"#!/usr/bin/env -S {interpreter} -I -S"
            hostile = tmp_path / "hostile"
            hostile.mkdir()
            for name in ("python", "python3", "sitecustomize.py", "json.py"):
                (hostile / name).write_text("raise RuntimeError('hostile startup ran')\n")
                (hostile / name).chmod(0o700)
            result = subprocess.run(
                [str(guard), "unsupported"],
                env={
                    "PATH": str(hostile),
                    "PYTHONPATH": str(hostile),
                    "PYTHONHOME": str(hostile),
                    "PYTHONSTARTUP": str(hostile / "sitecustomize.py"),
                },
                capture_output=True,
                text=True,
                timeout=5,
            )
            assert result.returncode == 1 and "Unsupported OCI runtime command" in result.stderr
            assert "hostile startup ran" not in result.stderr
            assert b"PRIVATE KEY" not in (templates / "ca.pem").read_bytes()
        finally:
            launch.close()
    if case != "template-modes":
        assert failure.value is original
    assert all(control.fileno() == -1 for control in sockets)
    if case == "socket-allocation":
        assert swept and [entry.name for entry in cache.iterdir()] == [".lock"]
    elif case == "egress-stop-failure":
        assert len(attempts) == 3 and all(not path.exists() for path in attempts)
        assert any("egress stop fault" in note for note in original.__notes__)
    elif case == "template-modes":
        assert len(attempts) == 3 and all(not path.exists() for path in attempts)
        endpoint = prepared[0].egress
        assert endpoint is not None and not endpoint._thread.is_alive()
        assert not endpoint.socket_path.parent.exists()
        assert modes["ca.pem"] == 0o444
        assert modes["daemon.toml"] == modes["bootstrap.json"] == modes["policy.json"] == 0o400
        assert modes["bootstrap.py"] == modes["guard.py"] == 0o500
    else:
        assert len(attempts) == 2 and not attempts[1].exists()
        assert any("removal fault" in note for note in original.__notes__)


@pytest.mark.parametrize("planted", ["directory", "symlink"])
def test_state_directory_is_never_reused(planted: str, tmp_path: Path) -> None:
    """Preparation fails on any existing state entry and neither follows nor changes it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "canary").write_text("kept")
    state = tmp_path / ".builder-example-rootless"
    if planted == "directory":
        state.mkdir()
        (state / "canary").write_text("kept")
    else:
        state.symlink_to(elsewhere)
    with pytest.raises(FileExistsError):
        create_state_directory(state)
    assert [entry.name for entry in elsewhere.iterdir()] == ["canary"]
    assert state.is_symlink() if planted == "symlink" else (state / "canary").exists()


def test_teardown_survives_a_concurrent_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep that runs once the session lock is gone leaves teardown's removal to it."""
    state = tmp_path / ".builder-example-rootless"
    (tmp_path / ".builder-example").mkdir()
    control, child = socket.socketpair()
    builder = PreparedBuilder(
        tmp_path / ".builder-example",
        state,
        (),
        control,
        child,
        state_lock=create_state_directory(state),
    )
    remove = shutil.rmtree
    swept: list[bool] = []

    def remove_with_sweep(path: Path, *args, **kwargs) -> None:
        if path == state and not swept:
            swept.append(True)
            (state / "session.lock").unlink()  # Teardown's removal has reached the lock.
            sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
            assert state.exists()
        remove(path, *args, **kwargs)

    monkeypatch.setattr(build_launch.shutil, "rmtree", remove_with_sweep)
    builder.close()
    assert swept and not list(tmp_path.iterdir())


def test_launcher_imports_without_fcntl() -> None:
    """Windows has no fcntl; importing the launcher must still work so test collection skips."""
    probe = "import sys; sys.modules['fcntl'] = None; import omnigent.sandbox.build_launch"
    subprocess.run([sys.executable, "-c", probe], check=True, timeout=60)


@pytest.mark.parametrize("replacement", ["safe", "symlink", "before-chmod", "during-chmod"])
def test_socket_publication_pins_the_filesystem_inode(
    replacement: str, builder_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder_directories(builder_root)
    endpoint = builder_root / "ipc" / "buildkitd.sock"
    target = builder_root / "untouched"
    target.write_text("kept")
    target.chmod(0o640)
    original_stat, original_chmod = os.stat, os.chmod
    replaced = False

    def replace() -> None:
        endpoint.rename(endpoint.with_suffix(".original"))
        endpoint.symlink_to(target)

    def stat_then_replace(path, *args, **kwargs):
        nonlocal replaced
        info = original_stat(path, *args, **kwargs)
        if (
            Path(path) == endpoint
            and not kwargs.get("follow_symlinks", True)
            and replacement == "before-chmod"
            and not replaced
        ):
            replaced = True
            replace()
        return info

    def chmod_then_replace(path, mode, *args, **kwargs) -> None:
        if replacement == "during-chmod":
            replace()
        original_chmod(path, mode, *args, **kwargs)

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        if replacement == "symlink":
            replace()
        monkeypatch.setattr(os, "stat", stat_then_replace)
        monkeypatch.setattr(os, "chmod", chmod_then_replace)
        before = set(os.listdir("/proc/self/fd"))
        if replacement == "safe":
            publish_endpoint(builder_root)
            assert endpoint.stat().st_mode & 0o777 == 0o600
        else:
            with pytest.raises((OSError, ValueError)):
                publish_endpoint(builder_root)
        assert set(os.listdir("/proc/self/fd")) == before
        assert target.read_text() == "kept" and target.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("fault", ["directory-lock", "symlink", "reap", "egress-stop"])
def test_teardown_attempts_every_resource_after_a_failure(
    fault: str,
    builder_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import fcntl

    from omnigent.inner.egress import ca
    from omnigent.sandbox import build_tools

    monkeypatch.setattr(ca, "_DEFAULT_CACHE_DIR", str(builder_root / "ca"))
    monkeypatch.setattr(build_tools, "_LOCK_WAIT_SECONDS", 0.01)
    root, state, endpoint = (
        builder_root / name
        for name in (".builder-example", ".builder-example-rootless", ".builder-example-egress")
    )
    root.mkdir()
    endpoint.mkdir()
    with contextlib.ExitStack() as resources:
        marker = create_state_directory(state)
        resources.callback(os.close, marker)
        control, child = socket.socketpair()
        resources.enter_context(control)
        resources.enter_context(child)
        handle = start_build_egress(BuildEgressGrant(("GET example.com/**",)), endpoint)
        resources.callback(handle.stop)
        builder = PreparedBuilder(
            root, state, (), control, child, egress=handle, state_lock=marker
        )
        resources.pop_all()
    original = OSError("cleanup fault")
    directory = None
    if fault == "symlink":
        saved = builder_root / "saved"
        state.rename(saved)
        (saved / "canary").write_text("kept")
        state.symlink_to(saved)
    elif fault == "directory-lock":
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(directory, fcntl.LOCK_EX)
        flock = fcntl.flock

        def require_nonblocking(descriptor: int, operation: int) -> None:
            assert operation & fcntl.LOCK_NB, "cleanup attempted a blocking lock"
            flock(descriptor, operation)

        monkeypatch.setattr(fcntl, "flock", require_nonblocking)
    elif fault == "reap":
        builder._process = subprocess.Popen(["/bin/true"])
        wait = subprocess.Popen.wait

        def fail_wait(process: subprocess.Popen, *args, **kwargs):
            result = wait(process, *args, **kwargs)
            if process is builder._process:
                raise original
            return result

        monkeypatch.setattr(subprocess.Popen, "wait", fail_wait)
    else:
        join = threading.Thread.join

        def fail_join(thread: threading.Thread, *args, **kwargs) -> None:
            join(thread, *args, **kwargs)
            if thread is handle._thread:
                raise original

        monkeypatch.setattr(threading.Thread, "join", fail_join)
    try:
        with pytest.raises(OSError) as failure:
            builder.close()
        if fault in {"reap", "egress-stop"}:
            assert failure.value is original
        if fault == "directory-lock":
            assert isinstance(failure.value, TimeoutError) and state.is_dir()
        elif fault == "symlink":
            assert state.is_symlink() and (state / "canary").read_text() == "kept"
        else:
            assert not state.exists()
        assert "Builder cleanup failed" in caplog.text
        assert not root.exists() and not endpoint.exists() and not handle._thread.is_alive()
        assert control.fileno() == child.fileno() == -1 and builder.state_lock is None
        with pytest.raises(OSError):
            os.fstat(marker)
    finally:
        if directory is not None:
            os.close(directory)
    if fault in {"directory-lock", "symlink"}:
        sweep_stale_builders(builder_root, (builder_root / "rootlesskit", Path(sys.executable)))
        if fault == "directory-lock":
            assert not state.exists()
        else:
            assert state.is_symlink() and (state / "canary").read_text() == "kept"
            assert "Could not remove stale builder" in caplog.text


@pytest.mark.parametrize("blocked", ["live", "symlink", "deep-tree", "discovery"])
def test_cache_lock_and_recovery_work_are_bounded(
    blocked: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    from omnigent.sandbox import build_tools

    monkeypatch.setattr(build_tools, "_LOCK_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(build_launch, "_SWEEP_ENTRY_LIMIT", 4)
    monkeypatch.setattr(build_launch, "_SWEEP_BUILDER_LIMIT", 2)
    lock = tmp_path / ".lock"
    lock.touch()
    with lock.open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        flock = fcntl.flock

        def nonblocking(descriptor: int, operation: int) -> None:
            assert operation & fcntl.LOCK_NB
            flock(descriptor, operation)

        monkeypatch.setattr(fcntl, "flock", nonblocking)
        before = set(os.listdir("/proc/self/fd"))
        with pytest.raises(TimeoutError), build_launch._cache_lock(tmp_path):
            pytest.fail("must not acquire a held lock")
        assert set(os.listdir("/proc/self/fd")) == before
    roots = [tmp_path / f".builder-{index}" for index in range(8)]
    for root in roots:
        root.mkdir()
    sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
    assert sum(not root.exists() for root in roots) == 2
    target = next(root for root in roots if root.exists())
    for index in range(10):
        (target / str(index)).touch()
    monkeypatch.setattr(build_launch, "_SWEEP_ENTRY_LIMIT", 128)
    monkeypatch.setattr(build_launch, "_SWEEP_BUILDER_LIMIT", 8)
    monkeypatch.setattr(build_launch, "_SWEEP_REMOVAL_LIMIT", 2)
    sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
    assert len(list(target.iterdir())) == 8
    canary = tmp_path / "canary"
    canary.write_text("kept")
    (target / "link").symlink_to(canary)
    monkeypatch.setattr(build_launch, "_SWEEP_REMOVAL_LIMIT", 16)
    sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
    assert not target.exists() and canary.read_text() == "kept"
    monkeypatch.setattr(build_launch, "_SWEEP_BUILDER_LIMIT", 4)
    monkeypatch.setattr(build_launch, "_SWEEP_REMOVAL_LIMIT", 256)
    if blocked == "deep-tree":
        stale = tmp_path / ".builder-deep"
        directory = stale
        for _ in range(300):
            directory /= "d"
        directory.mkdir(parents=True)
        (directory / "link").symlink_to(canary)
        for _ in range(8):
            sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
            if not stale.exists():
                break
        assert not stale.exists() and canary.read_text() == "kept"
        return
    if blocked == "discovery":
        cache = tmp_path / "cache"
        cache.mkdir()
        roots = [cache / f".builder-prefix-{index}" for index in range(192)]
        discovery_locks = {}
        for index, root in enumerate(roots):
            root.mkdir()
            state = root.with_name(root.name + "-rootless")
            if index % 2:
                discovery_locks[root] = create_state_directory(state)
            else:
                state.symlink_to(root, target_is_directory=True)
            (cache / f"metadata-{index}").touch()
        try:
            with os.scandir(cache) as entries:
                names = [entry.name for entry in entries]
            stale = next(root for root in roots if names.index(root.name) > 128)
            state = stale.with_name(stale.name + "-rootless")
            if stale in discovery_locks:
                os.close(discovery_locks.pop(stale))
                shutil.rmtree(state)
            else:
                state.unlink()
            with os.scandir(cache) as entries:
                assert stale.name not in [entry.name for entry in entries][:128]
            for _ in range(256):
                sweep_stale_builders(cache, (cache / "rootlesskit", Path(sys.executable)))
                assert len(build_launch._SWEEP_DISCOVERY) <= build_launch._SWEEP_CACHE_LIMIT
                assert len(build_launch._SWEEP_DISCOVERY[cache].pending) <= 128
                if not stale.exists():
                    break
            assert not stale.exists()
            for index, root in enumerate(roots):
                if root == stale:
                    continue
                assert root.is_dir()
                state = root.with_name(root.name + "-rootless")
                assert state.is_dir() if index % 2 else state.is_symlink()
                assert (cache / f"metadata-{index}").is_file()
        finally:
            for descriptor in discovery_locks.values():
                os.close(descriptor)
        return
    live_locks: list[int] = []
    blocked_roots = [tmp_path / f".builder-live-{index}" for index in range(4)]
    try:
        for root in blocked_roots:
            root.mkdir()
            state = root.with_name(root.name + "-rootless")
            if blocked == "live":
                live_locks.append(create_state_directory(state))
            else:
                state.symlink_to(root, target_is_directory=True)
        stale = tmp_path / ".builder-z-stale"
        stale.mkdir()
        sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
        assert stale.exists()
        sweep_stale_builders(tmp_path, (tmp_path / "rootlesskit", Path(sys.executable)))
        assert not stale.exists() and all(root.exists() for root in blocked_roots)
    finally:
        for descriptor in live_locks:
            os.close(descriptor)


# Pinned release hosts the tool cache downloads from, through a filtered egress proxy.
_RELEASE_RULES = (
    "GET github.com/**",
    "GET objects.githubusercontent.com/**",
    "GET release-assets.githubusercontent.com/**",
    "GET download.docker.com/**",
)
# The bootstrap needs os.pidfd_open, which some standalone interpreter builds lack.
_SYSTEM_PYTHON = Path("/usr/bin/python3")
# A session that starts a builder, reports it, then waits to be killed.
_SESSION = """
import sys, time
from pathlib import Path
import pytest
from tests._helpers.egress_ca import prepare_isolated_egress_ca
from tests.inner.test_build_bootstrap import _real_builder
engine, workspace = Path(sys.argv[1]), Path(sys.argv[2])
sys.executable = sys.argv[3]
prepare_isolated_egress_ca(engine / "ca", pytest.MonkeyPatch())
builder = _real_builder(engine, workspace)
builder.start()
print(builder._process.pid, builder.root, flush=True)
time.sleep(600)
"""


def _engine_gaps() -> tuple[str, ...]:
    """Host prerequisites a real engine start needs, in the product's own diagnostic words."""
    # Only namespaces, ID mapping and AppArmor matter here; nothing runs a RUN step.
    host = replace(
        inspect_build_host("linux_bwrap"),
        snapshotters=("native",),
        agent_budget=True,
        launcher_verified=True,
    )
    gaps = docker_build_diagnostics(host)[:-1]
    if shutil.which("bwrap", path="/usr/bin:/bin") is None:
        gaps += ("Bubblewrap is not installed.",)
    if not _SYSTEM_PYTHON.exists():
        gaps += ("No system interpreter at /usr/bin/python3.",)
    return gaps


@pytest.fixture(scope="module")
def engine_cache() -> Iterator[Path]:
    """Real pinned engine tools, fetched once through a filtered proxy into a short private root.

    The builder's sockets live under this root, so it sits directly under /tmp to stay
    within the kernel's socket-path limit.
    """
    if gaps := _engine_gaps():
        pytest.skip("Real builder prerequisites missing: " + " ".join(gaps))
    root = Path(tempfile.mkdtemp(prefix="bk-", dir="/tmp"))
    try:
        with pytest.MonkeyPatch.context() as patch:
            prepare_isolated_egress_ca(root / "ca", patch)
            (root / "release").mkdir(mode=0o700)
            release = start_egress_proxy(
                rules=_RELEASE_RULES,
                tmpdir=root / "release",
                allow_private_destinations=False,
                require_auth=True,
            )
            try:
                source = FilteredReleaseSource(
                    release.socket_path, release.ca_bundle_path, release.auth_token
                )
                prepare_tool_cache(root / "cache", source, write_paths=())
            finally:
                release.stop()
        yield root
    finally:
        # Tool generations are published read-only; anything else left here fails loudly.
        for directory, _, _ in os.walk(root):
            os.chmod(directory, 0o700)
        shutil.rmtree(root)


def _real_builder(engine: Path, workspace: Path) -> PreparedBuilder:
    """Prepare a builder from the cached tools; the source is unused once the cache is valid."""
    return prepare_builder(
        engine / "cache",
        FilteredReleaseSource(engine / "none", engine / "none", "unused"),
        SandboxPolicy("linux_bwrap", True, None, [], [], False),
        workspace,
        egress=BuildEgressGrant(("GET registry.example.com/**",)),
        snapshotter="native",
    )


def _builder_entries(engine: Path) -> list[str]:
    return sorted(
        entry.name
        for entry in (engine / "cache").iterdir()
        if entry.name.startswith((".builder-", ".cleanup-"))
    )


def _descendants(pid: int) -> set[int]:
    """Return *pid* and every process below it, read from /proc."""
    parents = {}
    for status in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError, IndexError, ValueError):
            fields = status.read_text().rsplit(")", 1)[1].split()
            parents[int(status.parent.name)] = int(fields[1])
    found = {pid}
    while frontier := {child for child, parent in parents.items() if parent in found} - found:
        found |= frontier
    return found


def _running(pids: set[int]) -> list[int]:
    """Processes still alive; exited ones the system has yet to reap count as gone."""
    alive = []
    for pid in pids:
        with contextlib.suppress(OSError, IndexError):
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                alive.append(pid)
    return alive


@pytest.mark.parametrize("case", ["success", "engine-fails", "helper-killed", "session-killed"])
def test_real_engine_teardown(
    case: str, engine_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every ending leaves no builder process or state, subordinate-owned files included."""
    session_python = sys.executable
    monkeypatch.setattr(sys, "executable", str(_SYSTEM_PYTHON.resolve()))
    prepare_isolated_egress_ca(engine_cache / "ca", monkeypatch)
    if case == "session-killed":
        # A live session's builder must survive the sweep that removes the dead one.
        other = _real_builder(engine_cache, tmp_path)
        session = subprocess.Popen(
            [session_python, "-c", _SESSION, str(engine_cache), str(tmp_path), sys.executable],
            cwd=Path(__file__).parents[2],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            assert session.stdout is not None
            helper, root = session.stdout.readline().split()
            tree = _descendants(int(helper))
            # The whole session dies at once, its helper with it, so nothing in it cleans up.
            os.killpg(int(helper), signal.SIGKILL)
        finally:
            session.kill()
            session.wait()
        poll_until(lambda: not _running(tree), timeout_s=30)
        assert os.stat(root).st_uid != os.getuid()
        next_builder = _real_builder(engine_cache, tmp_path)
        assert not Path(root).exists()
        assert other.root.exists() and other.rootless_state.exists()
        next_builder.close()
        other.close()
    else:
        builder = _real_builder(engine_cache, tmp_path)
        try:
            builder.start()
            assert builder._process is not None
            tree = _descendants(builder._process.pid)
            # The mapping owns the running builder's state, which the runner cannot remove.
            assert os.stat(builder.root).st_uid != os.getuid()
            if case == "engine-fails":
                (engine,) = (
                    pid for pid in tree if Path(f"/proc/{pid}/comm").read_text() == "buildkitd\n"
                )
                os.kill(engine, signal.SIGKILL)
                builder._process.wait(timeout=30)
            elif case == "helper-killed":
                os.killpg(builder._process.pid, signal.SIGKILL)
                builder._process.wait(timeout=30)
                assert os.stat(builder.root).st_uid != os.getuid()
        finally:
            builder.close()
    assert _builder_entries(engine_cache) == []
    poll_until(lambda: not _running(tree), timeout_s=30)
    open_files = []
    for descriptor in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            open_files.append(os.readlink(f"/proc/self/fd/{descriptor}"))
    assert not any("session.lock" in path for path in open_files)


def test_preparation_leaves_a_live_state_directory(
    engine_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name collision with another session's state fails without removing that state."""
    monkeypatch.setattr(sys, "executable", str(_SYSTEM_PYTHON.resolve()))
    prepare_isolated_egress_ca(engine_cache / "ca", monkeypatch)
    planted = engine_cache / "cache" / ".builder-collide-rootless"
    lock = create_state_directory(planted)
    try:
        (planted / "canary").write_text("kept")
        monkeypatch.setattr(tempfile, "_get_candidate_names", lambda: iter(["collide"]))
        with pytest.raises(FileExistsError):
            _real_builder(engine_cache, tmp_path)
        assert (planted / "canary").read_text() == "kept"
        assert not (engine_cache / "cache" / ".builder-collide").exists()
    finally:
        os.close(lock)
        shutil.rmtree(planted)
