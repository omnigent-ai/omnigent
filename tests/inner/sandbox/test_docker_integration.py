"""Opt-in real Docker and kernel boundaries, without a model or browser."""

from __future__ import annotations

import http.server
import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment
from omnigent.inner.sandbox import create_exec_launcher, resolve_sandbox
from omnigent.sandbox.docker import DockerEnvironment, _engine_request
from omnigent.sandbox.docker_limits import _discover_delegation, _operator_delegation
from omnigent.sandbox.docker_paths import docker_control_root
from tests._helpers.polling import poll_until, wait_for_terminal_screen
from tests.inner.sandbox.conftest import run_async
from tests.inner.sandbox.test_harness_containment import _HARNESSES, _prepared_launch

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.environ.get("OMNIGENT_TEST_DOCKER") != "1",
    reason="Requires an explicitly enabled Linux Docker host with delegated cgroups",
)


def test_generic_cli_starts_without_resource_environment_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("OMNIGENT_DOCKER_CGROUPS", raising=False)
    if _operator_delegation() is None and _discover_delegation() is None:
        if shutil.which("systemd-run") is None:
            pytest.skip("Host has no automatic resource delegation")
    executable = shutil.which("docker")
    assert executable is not None
    environment = create_os_environment(
        OSEnvSpec(
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(
                docker=True, allow_network=False, read_paths=[str(Path(executable).parent)]
            ),
        )
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    try:
        result = run_async(environment.shell("docker info --format '{{.SecurityOptions}}'"))
        assert result.get("exit_code") == 0, result
        assert "rootless" in result["stdout"], result
    finally:
        environment.close()


@pytest.fixture(scope="module")
def docker_environment(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[CallerProcessOSEnvironment, Path, Path, Path]]:
    root = tmp_path_factory.mktemp("docker-boundary")
    workspace = root / "workspace"
    readonly = root / "readonly"
    workspace.mkdir()
    readonly.mkdir()
    (workspace / "message.txt").write_text("sandbox check\n")
    (workspace / ".secret").write_text("protected-workspace-sentinel")
    (readonly / "original.txt").write_text("original")
    outside = root / "outside.txt"
    outside.write_text("ungranted-host-sentinel")
    (workspace / "Dockerfile").write_text(
        "FROM busybox:1.37\nCOPY message.txt /message.txt\n"
        'RUN cat /message.txt\nCMD ["cat", "/message.txt"]\n'
    )
    executable = shutil.which("docker")
    assert executable is not None
    spec = OSEnvSpec(
        cwd=str(workspace),
        sandbox=OSEnvSandboxSpec(
            docker=True,
            write_paths=[str(workspace)],
            # Masks must override even a deliberate grant of the control parent.
            read_paths=[str(readonly), str(Path(executable).parent), str(docker_control_root())],
        ),
    )
    environment = create_os_environment(spec, relaunch_when_stale=True)
    assert isinstance(environment, CallerProcessOSEnvironment)
    try:
        if archive := os.environ.get("OMNIGENT_TEST_DOCKER_IMAGE_ARCHIVE"):
            image = workspace / "base-image.tar"
            shutil.copyfile(archive, image)
            result = run_async(environment.shell("docker load -i base-image.tar", timeout=120))
            assert result.get("exit_code") == 0, result
            image.unlink()
        yield environment, workspace, readonly, outside
    finally:
        environment.close()


def test_generic_cli_build_run_bind_exec_and_private_volumes(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
) -> None:
    environment, workspace, _readonly, _outside = docker_environment
    result = run_async(environment.shell("docker build --no-cache -t sandbox-demo .", timeout=120))
    assert result.get("exit_code") == 0, result
    result = run_async(environment.shell("docker run --rm sandbox-demo"))
    assert result.get("exit_code") == 0, result
    assert result["stdout"].strip() == "sandbox check"
    result = run_async(
        environment.shell("docker build --network=host --no-cache -t forbidden-host-build .")
    )
    assert result.get("exit_code") != 0 and "not allowed" in result["stderr"], result
    result = run_async(environment.shell("docker run --rm --init busybox:1.37 true"))
    assert result.get("exit_code") == 0, result
    result = run_async(
        environment.shell(
            'docker run --rm --mount "type=bind,source=$PWD,target=/work" '
            "busybox:1.37 sh -c 'printf live > /work/created.txt'"
        )
    )
    assert result.get("exit_code") == 0, result
    assert (workspace / "created.txt").read_text() == "live"
    result = run_async(
        environment.shell("docker run -d --name sandbox-exec busybox:1.37 sleep 60")
    )
    assert result.get("exit_code") == 0, result
    try:
        result = run_async(environment.shell("docker exec sandbox-exec cat /proc/self/status"))
        assert result.get("exit_code") == 0, result
        assert "NoNewPrivs:\t1" in result["stdout"]
        result = run_async(environment.shell("docker exec --privileged sandbox-exec true"))
        assert result.get("exit_code") != 0, result
        assert "Privileged" in result["stderr"]
    finally:
        run_async(environment.shell("docker rm -f sandbox-exec"))
    result = run_async(
        environment.shell(
            "docker run --rm -v sandbox-volume:/data busybox:1.37 "
            "sh -c 'echo private > /data/value'"
        )
    )
    assert result.get("exit_code") == 0, result
    result = run_async(
        environment.shell("docker run --rm -v sandbox-volume:/data busybox:1.37 cat /data/value")
    )
    assert result.get("exit_code") == 0, result
    assert result["stdout"].strip() == "private"
    result = run_async(environment.shell("printf streamed | docker run --rm -i busybox:1.37 cat"))
    assert result.get("exit_code") == 0, result
    assert result["stdout"] == "streamed"


def test_host_denials_and_pinned_mount_sources(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
) -> None:
    environment, workspace, readonly, outside = docker_environment
    result = run_async(environment.shell("docker run --rm --privileged busybox:1.37 true"))
    assert result.get("exit_code") != 0, result
    assert "Privileged" in result["stderr"]
    result = run_async(
        environment.shell(
            f"docker run --rm -v {shlex.quote(str(outside))}:/outside busybox:1.37 cat /outside"
        )
    )
    assert result.get("exit_code") != 0, result
    assert "outside the sandbox" in result["stderr"]
    result = run_async(
        environment.shell(
            f"docker run --rm -v {shlex.quote(str(readonly))}:/readonly:rw "
            "busybox:1.37 sh -c 'echo changed > /readonly/original.txt'"
        )
    )
    assert result.get("exit_code") != 0, result
    assert "Read-only file system" in result["stderr"]
    assert (readonly / "original.txt").read_text() == "original"
    result = run_async(
        environment.shell('docker run --rm -v "$PWD:/work" busybox:1.37 cat /work/message.txt')
    )
    assert result.get("exit_code") == 0 and result["stdout"].strip() == "sandbox check", result
    result = run_async(
        environment.shell('docker run --rm -v "$PWD:/work" busybox:1.37 cat /work/.secret')
    )
    assert "protected-workspace-sentinel" not in result["stdout"]
    service = environment._helper._docker_environment
    assert service is not None and service.root is not None
    link = workspace / "source-link"
    link.symlink_to(service.root / "config", target_is_directory=True)
    try:
        result = run_async(
            environment.shell(
                'docker run --rm -v "$PWD/source-link:/stolen" busybox:1.37 ls /stolen'
            )
        )
        assert result.get("exit_code") != 0, result
        assert "symlink" in result["stderr"], result
    finally:
        link.unlink()
    for endpoint in (service.root / "engine/api.sock", Path("/var/run/docker.sock")):
        result = run_async(
            environment.shell(f"docker --host unix://{shlex.quote(str(endpoint))} info")
        )
        assert result.get("exit_code") != 0, result


def test_raw_api_and_the_shared_native_launcher_use_the_same_admission(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
) -> None:
    environment, workspace, _readonly, _outside = docker_environment
    result = run_async(environment.shell("docker version --format '{{.Server.Version}}'"))
    assert result.get("exit_code") == 0, result
    service = environment._helper._docker_environment
    assert service is not None and service.root is not None
    endpoint = service.root / "client/api.sock"
    status, body = _engine_request(
        endpoint,
        "POST",
        "/containers/create",
        json.dumps(
            {
                "Image": "busybox:1.37",
                "HostConfig": {"Runtime": "runc"},
            }
        ).encode(),
    )
    assert status == 403
    assert "Runtime" in json.loads(body)["message"]
    assert service.process is not None
    prepared, client_env = service.prepare()
    executable = shutil.which("docker")
    assert executable is not None
    launcher = create_exec_launcher(executable, prepared, cwd=str(workspace))
    try:
        completed = subprocess.run(
            [launcher, "run", "--rm", "busybox:1.37", "echo", "native-launcher"],
            cwd=workspace,
            env={"PATH": os.defpath, **client_env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "native-launcher"
    finally:
        Path(launcher).unlink(missing_ok=True)


@pytest.mark.parametrize(
    "headers,body",
    [
        (b"Content-Length: 0\r\nContent-Length: 1\r\n", b"x"),
        (b"Content-Length: 0\r\nTransfer-Encoding: chunked\r\n", b"0\r\n\r\n"),
        (b"Content-Length: -1\r\n", b""),
        (b"Content-Length: 67108865\r\n", b""),
        (b"Content-Length: 1024\r\n", b"x"),
        (b"Transfer-Encoding: gzip\r\n", b""),
        (b"Transfer-Encoding: chunked\r\n", b"not-a-size\r\n"),
        (b"Transfer-Encoding: chunked\r\n", b"1\r\nxXX"),
        (b"Transfer-Encoding: chunked\r\n", b"0\r\nX-Trailer: value\r\n\r\n"),
    ],
)
def test_ambiguous_raw_http_cannot_smuggle_another_engine_request(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
    headers: bytes,
    body: bytes,
) -> None:
    environment, _workspace, _readonly, _outside = docker_environment
    result = run_async(environment.shell("docker info --format '{{.Driver}}'"))
    assert result.get("exit_code") == 0, result
    service = environment._helper._docker_environment
    assert service is not None and service.root is not None
    endpoint = service.root / "client/api.sock"
    create_body = b'{"Image":"omnigent-sandbox-probe","Cmd":["/probe","--probe"]}'
    status, created = _engine_request(endpoint, "POST", "/containers/create", create_body)
    assert status == 201, created
    assert (
        _engine_request(endpoint, "DELETE", f"/containers/{json.loads(created)['Id']}")[0] == 204
    )
    status, original = _engine_request(endpoint, "GET", "/containers/json?all=1")
    assert status == 200
    pipeline = (
        b"POST /containers/create?name=smuggled HTTP/1.1\r\nHost: docker\r\n"
        + f"Content-Length: {len(create_body)}\r\n\r\n".encode()
        + create_body
    )
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect(str(endpoint))
        connection.sendall(
            b"GET /_ping HTTP/1.1\r\nHost: docker\r\n" + headers + b"\r\n" + body + pipeline
        )
        connection.shutdown(socket.SHUT_WR)
        response = bytearray()
        try:
            while part := connection.recv(65536):
                response.extend(part)
        except ConnectionResetError:
            pass
    assert response.startswith(b"HTTP/1.1 403"), response
    assert response.count(b"HTTP/1.1 ") == 1, response
    status, current = _engine_request(endpoint, "GET", "/containers/json?all=1")
    assert status == 200
    assert {row["Id"] for row in json.loads(current)} == {
        row["Id"] for row in json.loads(original)
    }
    assert _engine_request(endpoint, "GET", "/_ping") == (200, b"OK")


def test_engine_mount_authority_cannot_unmask_or_make_host_grants_writable(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
) -> None:
    environment, workspace, readonly, _outside = docker_environment
    result = run_async(environment.shell("docker info --format '{{.Driver}}'"))
    assert result.get("exit_code") == 0, result
    service = environment._helper._docker_environment
    assert service is not None and service.root is not None and service.limits is not None
    members = (service.limits.directories[0] / "cgroup.procs").read_text().split()
    daemon = next(
        identifier
        for identifier in members
        if Path(f"/proc/{identifier}/cmdline").read_bytes().split(b"\0")[0].endswith(b"/dockerd")
    )
    # Exercise trusted engine authority, without the workload's seccomp restrictions.
    probe = f"""
import ctypes, os, pathlib
libc = ctypes.CDLL(None, use_errno=True)
assert libc.unshare(0x00020000) == 0
data = pathlib.Path({str(service.root / "data")!r})
storage = os.statvfs(data)
assert storage.f_blocks * storage.f_frsize == 2 * 1024**3
assert storage.f_files == 131072
assert libc.mount(None, os.fsencode(data), None, 32, b'size=4294967296') != 0, \
    'engine resized parent-owned storage'
def assert_masked(path):
    try:
        value = path.read_bytes()
    except OSError:
        return
    assert value != b'protected-workspace-sentinel', 'engine recovered a masked host file'
secret = pathlib.Path({str(workspace / ".secret")!r})
assert_masked(secret)
assert pathlib.Path({str(readonly / "original.txt")!r}).read_text() == 'original'
assert libc.umount2(os.fsencode(secret), 2) != 0, 'engine removed a locked mask'
assert libc.mount(None, os.fsencode({str(readonly)!r}), None, 32 | 4096, None) != 0, \
    'engine made a locked grant writable'
target = pathlib.Path({str(service.root / "data/tmp/nonrecursive")!r})
target.mkdir()
if libc.mount(os.fsencode({str(workspace)!r}), os.fsencode(target), None, 4096, None) == 0:
    assert_masked(target / '.secret')
print('locked mount boundary active')
"""
    completed = subprocess.run(
        [
            "nsenter",
            "--target",
            daemon,
            "--user",
            "--preserve-credentials",
            "--mount",
            "--",
            sys.executable,
            "-I",
            "-c",
            probe,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "locked mount boundary active"


def test_network_disabled_service_and_endpoint_teardown(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executable = shutil.which("docker")
    assert executable is not None
    environment = create_os_environment(
        OSEnvSpec(
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(
                docker=True,
                allow_network=False,
                write_paths=[str(workspace)],
                read_paths=[str(Path(executable).parent)],
            ),
        )
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    try:
        result = run_async(
            environment.shell(
                "docker run --rm --network=none omnigent-sandbox-probe /probe --probe",
                timeout=120,
            )
        )
        assert result.get("exit_code") == 0, result
        assert result["stdout"].strip() == "sandbox profile active"
        result = run_async(
            environment.shell(
                "docker run --rm --network=host omnigent-sandbox-probe /probe --probe"
            )
        )
        assert result.get("exit_code") != 0, result
        assert "external networks" in result["stderr"]
        service = environment._helper._docker_environment
        assert service is not None and service.root is not None and service.limits is not None
        service_root = service.root
        cgroups = list(service.limits.directories)
    finally:
        environment.close()
    assert not service_root.exists()
    assert all(not directory.exists() for directory in cgroups)
    with socket.socket(socket.AF_UNIX) as connection:
        with pytest.raises(OSError):
            connection.connect(str(service_root / "client/api.sock"))


def test_payload_and_daemon_network_denials_and_cross_sandbox_endpoints(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
    tmp_path: Path,
) -> None:
    environment, workspace, _readonly, _outside = docker_environment
    accepted: list[bool] = []

    class Listener(http.server.BaseHTTPRequestHandler):
        def handle(self) -> None:
            accepted.append(True)
            super().handle()

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "7")
            self.end_headers()
            self.wfile.write(b"allowed")

        def log_message(self, format: str, *args: object) -> None:
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        address = route.getsockname()[0]
    listener = http.server.ThreadingHTTPServer((address, 0), Listener)
    thread = threading.Thread(target=lambda: listener.serve_forever(poll_interval=0.01))
    thread.start()
    peer_workspace = tmp_path / "peer"
    peer_workspace.mkdir()
    executable = shutil.which("docker")
    assert executable is not None
    peer = create_os_environment(
        OSEnvSpec(
            cwd=str(peer_workspace),
            sandbox=OSEnvSandboxSpec(
                docker=True,
                allow_network=False,
                write_paths=[str(peer_workspace)],
                read_paths=[str(Path(executable).parent), str(docker_control_root())],
            ),
        )
    )
    assert isinstance(peer, CallerProcessOSEnvironment)
    target = f"http://{address}:{listener.server_port}/"
    try:
        request = f"docker run --rm busybox:1.37 wget -qO- -T 2 {shlex.quote(target)}"
        result = run_async(environment.shell(request))
        assert result.get("exit_code") == 0, result
        assert result["stdout"] == "allowed"
        result = run_async(environment.shell("docker save -o public-image.tar busybox:1.37"))
        assert result.get("exit_code") == 0, result
        shutil.copyfile(workspace / "public-image.tar", peer_workspace / "public-image.tar")
        result = run_async(peer.shell("docker load -i public-image.tar", timeout=120))
        assert result.get("exit_code") == 0, result
        before = len(accepted)
        result = run_async(peer.shell(request, timeout=10))
        assert result.get("exit_code") != 0, result
        assert any(
            text in result["stderr"].lower()
            for text in (
                "network is unreachable",
                "no route to host",
            )
        ), result
        assert len(accepted) == before
        result = run_async(
            peer.shell(
                f"docker pull {address}:{listener.server_port}/example:latest",
                timeout=10,
            )
        )
        assert result.get("exit_code") != 0, result
        assert any(
            text in result["stderr"].lower()
            for text in (
                "network is unreachable",
                "no route to host",
            )
        ), result
        assert len(accepted) == before
        result = run_async(peer.shell("docker run --rm busybox:1.37 echo offline-ready"))
        assert result.get("exit_code") == 0 and result["stdout"].strip() == "offline-ready", result
        owner_service = environment._helper._docker_environment
        peer_service = peer._helper._docker_environment
        assert owner_service is not None and owner_service.root is not None
        assert peer_service is not None and peer_service.root is not None
        for caller, other in ((environment, peer_service.root), (peer, owner_service.root)):
            result = run_async(
                caller.shell(
                    f"docker --host unix://{shlex.quote(str(other / 'client/api.sock'))} info"
                )
            )
            assert result.get("exit_code") != 0, result
    finally:
        peer.close()
        listener.shutdown()
        listener.server_close()
        thread.join(timeout=5)


def test_published_ports_are_reachable_only_through_the_local_forwarder(
    docker_environment: tuple[CallerProcessOSEnvironment, Path, Path, Path],
) -> None:
    environment, _workspace, _readonly, _outside = docker_environment
    result = run_async(
        environment.shell(
            "docker run -d --name sandbox-http -p 127.0.0.1::8080 busybox:1.37 "
            "sh -c 'mkdir -p /www; echo published > /www/index.html; "
            "exec httpd -f -p 8080 -h /www'"
        )
    )
    assert result.get("exit_code") == 0, result
    try:
        result = run_async(environment.shell("docker port sandbox-http 8080/tcp"))
        assert result.get("exit_code") == 0, result
        assert result["stdout"].startswith("127.0.0.1:")
        port = int(result["stdout"].strip().rpartition(":")[2])

        def published() -> bool:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.5) as response:
                    return response.read() == b"published\n"
            except (OSError, urllib.error.URLError):
                return False

        poll_until(published, timeout_s=5, interval_s=0.05)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect(("192.0.2.1", 9))
            address = route.getsockname()[0]
        with pytest.raises(ConnectionRefusedError):
            with socket.create_connection((address, port), timeout=1):
                pytest.fail("Published Docker port accepted a non-loopback connection")
        result = run_async(environment.shell("docker run --rm -p 0.0.0.0::8080 busybox:1.37 true"))
        assert result.get("exit_code") != 0 and "loopback" in result["stderr"], result
    finally:
        run_async(environment.shell("docker rm -f sandbox-http"))


@pytest.mark.parametrize("fault", ["hardening", "exec", "builder"])
def test_missing_runtime_enforcement_refuses_service_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    import omnigent.sandbox.docker as docker_service

    original_copy = shutil.copyfile
    original_run = subprocess.run
    if fault == "hardening":
        source = Path(docker_service.__file__).with_name("docker_init.c")
        broken = tmp_path / "broken-init.c"
        original = source.read_text()
        call = 'install_filter("/.omnigent-runtime/hardening.bpf");'
        assert original.count(call) == 1
        broken.write_text(original.replace(call, "/* Trusted test fault: omit hardening. */"))

        def compile_fault(arguments, *args, **kwargs):
            if isinstance(arguments, list) and str(source) in arguments:
                arguments = [str(broken) if value == str(source) else value for value in arguments]
            return original_run(arguments, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", compile_fault)
    else:

        def copy_fault(source, destination, *args, **kwargs):
            result = original_copy(source, destination, *args, **kwargs)
            name = Path(source).name
            if fault == "exec" and name == "docker_runtime.py":
                source_text = Path(destination).read_text()
                call = 'restrict_process(process, settings["nonce"])'
                assert source_text.count(call) == 1
                Path(destination).write_text(source_text.replace(call, "pass"))
            if fault == "builder" and name == "docker_bootstrap.py":
                source_text = Path(destination).read_text()
                call = '"DOCKER_BUILDKIT_RUNC_COMMAND": settings["guard"],'
                assert source_text.count(call) == 1
                Path(destination).write_text(
                    source_text.replace(
                        call, f'"DOCKER_BUILDKIT_RUNC_COMMAND": {shutil.which("runc")!r},'
                    )
                )
            return result

        monkeypatch.setattr(shutil, "copyfile", copy_fault)
    policy = resolve_sandbox(
        OSEnvSpec(
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(docker=True, allow_network=False),
        ),
        tmp_path,
    )
    environment = DockerEnvironment(policy, tmp_path)
    captured = []
    original_close = environment.close

    def close():
        if environment.root is not None and environment.limits is not None:
            captured.append((environment.root, list(environment.limits.directories)))
        original_close()

    monkeypatch.setattr(environment, "close", close)
    expected = {
        "hardening": "sandbox socket filter was not applied",
        "exec": "Docker exec profile probe failed",
        "builder": "Docker build profile probe failed",
    }[fault]
    with pytest.raises(OSError, match=expected):
        environment.prepare()
    assert captured
    for root, groups in captured:
        assert not root.exists()
        assert all(not group.exists() for group in groups)


@pytest.mark.parametrize("termination", ["exit", "kill", "supervisor-kill", "tree-terminate"])
def test_native_owner_exit_and_crashes_reap_detached_workloads(
    tmp_path: Path, termination: str
) -> None:
    executable = shutil.which("docker")
    assert executable is not None
    spec = OSEnvSpec(
        cwd=str(tmp_path),
        sandbox=OSEnvSandboxSpec(
            docker=True,
            allow_network=False,
            write_paths=[str(tmp_path)],
            read_paths=[str(Path(executable).parent)],
        ),
    )
    launcher = create_exec_launcher("/bin/sh", resolve_sandbox(spec, tmp_path), cwd=str(tmp_path))
    owner = subprocess.Popen(
        [
            launcher,
            "-c",
            "docker run --network=none -d omnigent-sandbox-probe "
            '/probe --hold >/dev/null && printf "%s\\n" "$DOCKER_HOST" && read -r finish',
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
    )
    try:
        assert owner.stdout is not None and owner.stdin is not None
        assert select.select([owner.stdout], [], [], 60)[0], (
            "Native Docker owner never became ready"
        )
        endpoint = owner.stdout.readline().strip()
        assert endpoint.startswith("unix://"), endpoint
        root = Path(endpoint.removeprefix("unix://")).parent.parent
        settings = json.loads((root / "supervisor.json").read_text())
        cgroups = [Path(path) for path in settings["cgroups"]]
        if termination == "exit":
            owner.stdin.write("finish\n")
            owner.stdin.flush()
        elif termination == "kill":
            owner.kill()
        elif termination == "tree-terminate":
            from omnigent.inner._proc import terminate_tree

            terminate_tree(owner)
        else:
            # The supervisor itself is the direct member of each service cgroup.
            supervisor = next(
                int(identifier)
                for identifier in (cgroups[0] / "cgroup.procs").read_text().split()
                if b"--supervise" in Path(f"/proc/{identifier}/cmdline").read_bytes().split(b"\0")
            )
            os.kill(supervisor, signal.SIGKILL)
        poll_until(lambda: not root.exists(), timeout_s=15, interval_s=0.05)
        assert all(not directory.exists() for directory in cgroups)
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.communicate(timeout=10)
        Path(launcher).unlink(missing_ok=True)


@pytest.mark.parametrize("harness", _HARNESSES)
def test_harness_launch_paths_can_build_and_run_with_the_generic_cli(
    tmp_path: Path, harness: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Dockerfile").write_text(
        'FROM omnigent-sandbox-probe\nRUN ["/probe", "--probe"]\nCMD ["/probe", "--probe"]\n'
    )
    agent = tmp_path / "agent"
    agent.write_text(
        "#!/bin/sh\nset -e\n"
        "docker build --network=none --no-cache -t adapter-probe .\n"
        "docker run --network=none --rm adapter-probe\n"
    )
    agent.chmod(0o755)
    executable = shutil.which("docker")
    assert executable is not None
    spec = OSEnvSpec(
        cwd=str(workspace),
        sandbox=OSEnvSandboxSpec(
            docker=True,
            allow_network=False,
            write_paths=[str(workspace)],
            read_paths=[str(Path(executable).parent)],
        ),
    )
    launch_environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    with _prepared_launch(
        harness, agent, workspace, spec, worker_env=launch_environment
    ) as launcher:
        completed = subprocess.run(
            [launcher],
            cwd=workspace,
            env=launch_environment,
            capture_output=True,
            text=True,
            timeout=90,
        )
    assert completed.returncode == 0, completed.stderr
    assert "sandbox profile active" in completed.stdout


async def test_sdk_shell_tools_and_inherited_terminal_share_docker(tmp_path: Path) -> None:
    from omnigent.entities import DEFAULT_ENVIRONMENT_ID
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.runner.tool_dispatch import _execute_os_env_tool
    from omnigent.spec.types import AgentSpec
    from omnigent.terminals import TerminalRegistry

    (tmp_path / "Dockerfile").write_text(
        'FROM omnigent-sandbox-probe\nCMD ["/probe", "--probe"]\n'
    )
    executable = shutil.which("docker")
    assert executable is not None
    spec = AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(
                docker=True,
                allow_network=False,
                write_paths=[str(tmp_path)],
                read_paths=[str(Path(executable).parent)],
            ),
        ),
    )
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals, runner_workspace=tmp_path)
    try:
        for command in (
            "docker build --network=none -t sdk-probe . && "
            "printf 'DOCKER_HOST=%s\\n' \"$DOCKER_HOST\"",
            "docker run --network=none --rm sdk-probe",
        ):
            result = json.loads(
                await _execute_os_env_tool(
                    "sys_os_shell",
                    {"command": command},
                    agent_spec=spec,
                    conversation_id="docker-session",
                    resource_registry=registry,
                )
            )
            assert result.get("exit_code") == 0, result
            if command.startswith("docker build"):
                endpoint = result["stdout"].splitlines()[-1].removeprefix("DOCKER_HOST=")
                assert endpoint.startswith("unix://"), result
        assert "sandbox profile active" in result["stdout"]
        primary = registry.resolve_environment("docker-session", DEFAULT_ENVIRONMENT_ID, spec)
        assert isinstance(primary, CallerProcessOSEnvironment)
        service = primary._helper._docker_environment
        assert service is not None and service.root is not None and service.limits is not None
        service_root = service.root
        cgroups = list(service.limits.directories)
        terminal_endpoint = tmp_path / "terminal-endpoint.txt"
        instance = await terminals.launch(
            "docker-session",
            "shell",
            "main",
            TerminalEnvSpec(
                command="/bin/sh",
                args=[
                    "-c",
                    f'test "$DOCKER_HOST" = {shlex.quote(endpoint)} && '
                    f"printf '%s' \"$DOCKER_HOST\" > {shlex.quote(str(terminal_endpoint))} && "
                    "docker run --network=none --rm sdk-probe && "
                    "printf '\\nSHARED_DOCKER_READY\\n' && exec cat",
                ],
            ),
            parent_os_env=spec.os_env,
        )
        await wait_for_terminal_screen(
            instance,
            lambda screen: "sandbox profile active" in screen and "SHARED_DOCKER_READY" in screen,
            description="inherited terminal running the SDK-built image",
        )
        assert instance.os_env is primary
        assert terminal_endpoint.read_text() == endpoint
        assert await terminals.close("docker-session", "shell", "main")
        assert service_root.exists()
        assert primary._helper._docker_environment is service
        result = json.loads(
            await _execute_os_env_tool(
                "sys_os_shell",
                {"command": "docker run --network=none --rm sdk-probe"},
                agent_spec=spec,
                conversation_id="docker-session",
                resource_registry=registry,
            )
        )
        assert result.get("exit_code") == 0, result
        assert "sandbox profile active" in result["stdout"]
        assert primary._helper._docker_environment is service
    finally:
        await registry.cleanup_session("docker-session")
    assert not service_root.exists()
    assert all(not directory.exists() for directory in cgroups)
    with socket.socket(socket.AF_UNIX) as connection:
        with pytest.raises(OSError):
            connection.connect(endpoint.removeprefix("unix://"))


async def test_existing_docker_engine_cannot_reach_later_terminal_sockets(tmp_path: Path) -> None:
    from omnigent.entities import DEFAULT_ENVIRONMENT_ID
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.spec.types import AgentSpec
    from omnigent.terminals import TerminalRegistry

    executable = shutil.which("docker")
    assert executable is not None
    parent = OSEnvSpec(
        cwd=str(tmp_path),
        sandbox=OSEnvSandboxSpec(
            docker=True,
            write_paths=[str(tmp_path)],
            read_paths=["/tmp", str(docker_control_root()), str(Path(executable).parent)],
        ),
    )
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals, runner_workspace=tmp_path)
    environment = registry.resolve_environment(
        "socket-session", DEFAULT_ENVIRONMENT_ID, AgentSpec(spec_version=1, os_env=parent)
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    try:
        if archive := os.environ.get("OMNIGENT_TEST_DOCKER_IMAGE_ARCHIVE"):
            image = tmp_path / "base-image.tar"
            shutil.copyfile(archive, image)
            result = await environment.shell("docker load -i base-image.tar", timeout=120)
            assert result.get("exit_code") == 0, result
            image.unlink()
        # The engine's frozen policy predates both terminals and their socket denials.
        result = await environment.shell("docker run --rm busybox:1.37 true", timeout=120)
        assert result.get("exit_code") == 0, result
        service = environment._helper._docker_environment
        for docker in (True, False):
            instance = await terminals.launch(
                "socket-session",
                "shell",
                str(docker),
                TerminalEnvSpec(
                    command="cat",
                    os_env=None
                    if docker
                    else replace(parent, sandbox=replace(parent.sandbox, docker=False)),
                ),
                parent_os_env=parent,
            )
            assert instance.socket_path.is_socket(), "positive control: tmux must be listening"
            assert instance.socket_path.parent == docker_control_root()
            result = await environment.shell(
                f"docker run --rm -v {shlex.quote(str(instance.private_dir))}:/terminal:ro "
                "busybox:1.37 sh -c 'test ! -S /terminal/tmux.sock && echo SOCKET_HIDDEN'"
            )
            assert result.get("exit_code") == 0 and "SOCKET_HIDDEN" in result["stdout"], result
            for source in (
                instance.socket_path,
                instance.socket_path.parent,
                docker_control_root().parent,
            ):
                result = await environment.shell(
                    f"docker run --rm -v {shlex.quote(str(source))}:/control:ro busybox:1.37 true"
                )
                assert result.get("exit_code") != 0 and "control paths" in result["stderr"], result
            result = await environment.shell(f"test ! -S {shlex.quote(str(instance.socket_path))}")
            assert result.get("exit_code") == 0, result
            assert environment._helper._docker_environment is service
            assert await terminals.close("socket-session", "shell", str(docker))
            assert not instance.socket_path.exists()
    finally:
        await registry.cleanup_session("socket-session")
