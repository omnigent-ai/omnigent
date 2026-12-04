"""Private Linux Docker services owned by an Omnigent execution environment."""

from __future__ import annotations

import collections
import contextlib
import ctypes
import io
import json
import os
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

from omnigent.inner._seccomp import baseline_denylist_rules, export_seccomp_filter
from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend, _bwrap_extra_seccomp_rules
from omnigent.inner.sandbox import SandboxPolicy, with_additional_read_roots
from omnigent.sandbox.docker_limits import DockerLimits
from omnigent.sandbox.docker_paths import docker_control_root, ensure_docker_control_root
from omnigent.sandbox.docker_policy import DockerPolicy
from omnigent.sandbox.docker_proxy import DockerProxy

_STARTUP_TIMEOUT = 180.0


def _startup_remaining(deadline: float, ceiling: float = _STARTUP_TIMEOUT) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Docker sandbox service startup timed out")
    return min(remaining, ceiling)


def _tool(name: str) -> str:
    executable_path = os.pathsep.join([os.environ.get("PATH", os.defpath), "/usr/sbin", "/sbin"])
    value = shutil.which(name, path=executable_path)
    if value is None:
        raise OSError(f"Docker sandbox requires {name} on the execution host")
    return str(Path(value).resolve())


def _module_command(*arguments: str) -> list[str]:
    root = str(Path(__file__).resolve().parents[2])
    code = (
        f"import runpy,sys;sys.path.insert(0,{root!r});"
        "runpy.run_module('omnigent.sandbox.docker',run_name='__main__')"
    )
    return [sys.executable, "-I", "-c", code, *arguments]


class DockerEnvironment:
    """Prepare a confined engine and release it with its owning environment."""

    def __init__(self, policy: SandboxPolicy, cwd: Path) -> None:
        if (
            not sys.platform.startswith("linux")
            or not policy.active
            or policy.backend_type != "linux_bwrap"
        ):
            raise ValueError("Docker requires an active Linux Bubblewrap sandbox")
        if (
            policy.copy_on_write_roots
            or policy.credential_proxy
            or policy.git_ssh
            or policy.tcp_egress
        ):
            raise ValueError(
                "Docker sandbox does not yet support copy-on-write or brokered egress policies"
            )
        self.launch_policy = policy
        self.policy = (
            SandboxPolicy.from_jsonable(policy.docker_workload)
            if policy.docker_workload
            else policy
        )
        if self.policy.egress_socket_path:
            raise ValueError("Docker sandbox does not yet support brokered egress policies")
        self.policy = replace(
            self.policy,
            allow_network=self.policy.allow_network and policy.allow_network,
            credential_source_paths=list(
                {
                    *(self.policy.credential_source_paths or []),
                    *(policy.credential_source_paths or []),
                }
            ),
            deny_unix_socket_paths=list(
                {
                    *(self.policy.deny_unix_socket_paths or []),
                    *(policy.deny_unix_socket_paths or []),
                }
            ),
            mask_paths=list(
                {
                    *(self.policy.mask_paths or []),
                    *(policy.mask_paths or []),
                    *(policy.mask_scan_skip_roots or []),
                }
            ),
        )
        self.cwd = cwd.resolve()
        self.root: Path | None = None
        self.process: subprocess.Popen[str] | None = None
        self.reaper: subprocess.Popen[bytes] | None = None
        self.limits: DockerLimits | None = None

    def prepare(self) -> tuple[SandboxPolicy, dict[str, str]]:
        """Start once, returning only the client endpoint and private configuration."""
        if self.process is None:
            self.close()
            try:
                self._start()
            except BaseException:
                self.close()
                raise
        if self.process is None or self.process.poll() is not None or self.root is None:
            raise OSError("Docker sandbox service was lost; start a fresh execution environment")
        client = self.root / "client"
        return replace(self.launch_policy, docker_client_dir=str(client)), {
            "DOCKER_HOST": f"unix://{client}/api.sock",
            "DOCKER_CONFIG": str(client / "config"),
            "DOCKER_BUILDKIT": "1",
        }

    def _start(self) -> None:
        tools = {
            name: _tool(name)
            for name in (
                "rootlesskit",
                "bwrap",
                "dockerd",
                "runc",
                "cc",
                "ip",
                "iptables",
                "nsenter",
                "sysctl",
                "docker",
                "docker-proxy",
                "docker-init",
                "containerd",
                "containerd-shim-runc-v2",
            )
        }
        if os.getuid() == 0:
            raise OSError("Docker sandbox must run under an unprivileged host account")
        if self.policy.allow_network:
            _tool("slirp4netns")
        self.root = Path(tempfile.mkdtemp(prefix="service-", dir=ensure_docker_control_root()))
        self.limits = DockerLimits(self.root.name, self.policy.docker_cgroups)
        config, data, engine, client, rootless = [
            self.root / name for name in ("config", "data", "engine", "client", "rootless")
        ]
        for directory in (
            config,
            data,
            engine,
            client,
            rootless,
            config / "payload",
            config / "bin",
            config / "admissions",
            client / "config",
        ):
            directory.mkdir(mode=0o700)
        (client / "config" / "config.json").write_text("{}")
        buildx = shutil.which("docker-buildx")
        if buildx is not None:
            plugins = client / "config" / "cli-plugins"
            plugins.mkdir()
            shutil.copyfile(buildx, plugins / "docker-buildx")
            (plugins / "docker-buildx").chmod(0o555)
        payload = config / "payload"
        payload.chmod(0o755)
        (payload / "sys" / "fs" / "cgroup").mkdir(parents=True, mode=0o755)
        for name, rules in (
            ("baseline", baseline_denylist_rules()),
            ("hardening", _bwrap_extra_seccomp_rules()),
        ):
            with (payload / f"{name}.bpf").open("wb") as destination:
                export_seccomp_filter(rules, destination.fileno())
            (payload / f"{name}.bpf").chmod(0o444)
        compiled = subprocess.run(
            [
                tools["cc"],
                "-static",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                str(Path(__file__).with_name("docker_init.c")),
                "-o",
                str(payload / "init"),
            ],
            capture_output=True,
            timeout=60,
        )
        if compiled.returncode:
            raise OSError(
                "Docker sandbox static launcher compilation failed: "
                + compiled.stderr.decode(errors="replace")[-3000:]
            )
        (payload / "init").chmod(0o555)
        for name in ("docker_runtime.py", "docker_bootstrap.py"):
            shutil.copyfile(Path(__file__).with_name(name), config / name)
        runtime = config / "runtime.json"
        nonce = secrets.token_hex(16)
        runtime.write_text(
            json.dumps(
                {
                    "runc": tools["runc"],
                    "docker_init": tools["docker-init"],
                    "nonce": nonce,
                    "payload": str(payload),
                    "data": str(data),
                    "admissions": str(config / "admissions"),
                    "roots": [
                        str(path)
                        for path in [
                            self.cwd,
                            *(self.policy.read_roots or []),
                            *self.policy.write_roots,
                            *self.policy.write_files,
                        ]
                    ],
                }
            )
        )
        guard = config / "bin" / "runc"
        guard.write_text(
            "#!/bin/sh\nexec "
            + " ".join(
                shlex.quote(value)
                for value in (
                    sys.executable,
                    "-I",
                    str(config / "docker_runtime.py"),
                    str(runtime),
                )
            )
            + ' "$@"\n'
        )
        guard.chmod(0o555)
        daemon = config / "daemon.json"
        daemon.write_text(
            json.dumps(
                {
                    "hosts": [f"unix://{engine}/api.sock"],
                    "data-root": str(data / "docker"),
                    "exec-root": str(data / "run"),
                    "pidfile": str(data / "daemon.pid"),
                    "storage-driver": "vfs",
                    "builder": {
                        "Entitlements": {"network-host": False, "security-insecure": False}
                    },
                    "default-runtime": "omnigent",
                    "runtimes": {"omnigent": {"path": str(guard)}},
                    "exec-opts": ["native.cgroupdriver=cgroupfs"],
                    "log-driver": "json-file",
                    "log-opts": {"max-size": "10m", "max-file": "2"},
                    "userland-proxy": True,
                    "userland-proxy-path": tools["docker-proxy"],
                    "init-path": tools["docker-init"],
                }
            )
        )
        executable_directories = list(
            dict.fromkeys(str(Path(value).parent) for value in (tools["dockerd"], *tools.values()))
        )
        executable_path = os.pathsep.join(
            [
                str(config / "bin"),
                *executable_directories,
                "/usr/bin",
                "/bin",
                "/usr/sbin",
                "/sbin",
            ]
        )
        settings = {
            "data": str(data),
            "rootless": str(rootless),
            "guard": str(guard),
            "daemon_config": str(daemon),
            "dockerd": tools["dockerd"],
            "path": executable_path,
        }
        bootstrap = config / "bootstrap.json"
        bootstrap.write_text(json.dumps(settings))
        service_policy = replace(
            self.policy,
            docker=False,
            docker_client_dir=None,
            allow_network=True,
            bind_host_proc=False,
        )
        service_policy = with_additional_read_roots(service_policy, [config])
        command = BwrapSandboxBackend().wrap_launcher_argv(
            [
                sys.executable,
                "-I",
                str(config / "docker_bootstrap.py"),
                str(bootstrap),
            ],
            service_policy,
            self.cwd,
        )
        separator = next(
            index
            for index, value in enumerate(command[:-1])
            if value == "--remount-ro" and command[index + 1] == str(docker_control_root())
        )
        command[separator:separator] = [
            "--cap-add",
            "ALL",
            "--ro-bind",
            str(config),
            str(config),
            "--bind",
            str(data),
            str(data),
            "--bind",
            str(engine),
            str(engine),
            "--ro-bind",
            str(rootless),
            str(rootless),
            "--tmpfs",
            "/run",
        ]
        for source, target in self.limits.mounts:
            command[command.index("--") : command.index("--")] = ["--ro-bind", str(source), target]
        # The daemon binaries can be operator-installed outside the standard roots.
        for path in sorted({str(Path(value).parent) for value in tools.values()}):
            if not any(
                Path(path).is_relative_to(root)
                for root in (Path("/usr"), Path("/bin"), Path("/sbin"))
            ):
                command[command.index("--") : command.index("--")] = ["--ro-bind", path, path]
        supervisor = self.root / "supervisor.json"
        startup_deadline = time.monotonic() + _STARTUP_TIMEOUT
        supervisor.write_text(
            json.dumps(
                {
                    "command": [
                        tools["rootlesskit"],
                        f"--state-dir={rootless}",
                        "--pidns",
                        f"--net={'slirp4netns' if self.policy.allow_network else 'none'}",
                        "--disable-host-loopback",
                        f"--port-driver={'builtin' if self.policy.allow_network else 'none'}",
                        *command,
                    ],
                    "policy": self.policy.to_jsonable(),
                    "cwd": str(self.cwd),
                    "engine": str(engine / "api.sock"),
                    "client": str(client / "api.sock"),
                    "admissions": str(config / "admissions"),
                    "probe": str(payload / "init"),
                    "nonce": nonce,
                    "docker": tools["docker"],
                    "path": executable_path,
                    "owner": os.getpid(),
                    "startup_deadline": startup_deadline,
                    "cgroups": [str(directory) for directory in self.limits.directories],
                }
            )
        )
        environment = {
            "PATH": settings["path"],
            "HOME": str(client / "config"),
            "PYTHONUNBUFFERED": "1",
        }
        command = _module_command("--supervise", str(supervisor))
        self.process = self.limits.start_in_scope(command, environment)
        if self.process is None:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=environment,
                start_new_session=True,
            )
            self.limits.attach(self.process.pid)
        assert self.process.stdin is not None and self.process.stdout is not None
        descriptor = os.pidfd_open(self.process.pid)
        try:
            self.reaper = subprocess.Popen(
                _module_command("--reap", str(supervisor), str(descriptor)),
                pass_fds=(descriptor,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                env={"PATH": os.defpath},
                start_new_session=True,
            )
        finally:
            os.close(descriptor)
        self.process.stdin.write("start\n")
        self.process.stdin.flush()
        if not select.select([self.process.stdout], [], [], _startup_remaining(startup_deadline))[
            0
        ]:
            raise OSError("Docker sandbox service startup timed out")
        result = self.process.stdout.readline().strip()
        if result != "ready":
            raise OSError(f"Docker sandbox service startup failed: {result}")

    def close(self) -> None:
        errors: list[OSError | subprocess.SubprocessError] = []
        process = self.process
        if process is not None:
            try:
                if process.stdin is not None:
                    with contextlib.suppress(BrokenPipeError):
                        process.stdin.close()
            except OSError as error:
                errors.append(error)
            try:
                if process.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(error)
            for stream in (process.stdout, process.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError as error:
                    errors.append(error)
            if not errors:
                self.process = None
        if self.reaper is not None:
            try:
                self.reaper.wait(timeout=15)
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(error)
            else:
                self.reaper = None
        if self.limits is not None:
            try:
                self.limits.close()
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(error)
            else:
                self.limits = None
        # Keep service state available to retry teardown or reap surviving workloads.
        if errors:
            raise errors[0]
        if self.root is not None:
            if self.root.exists():
                shutil.rmtree(self.root)
            self.root = None


def _engine_request(
    endpoint: Path, method: str, path: str, body: bytes = b"", timeout: float = 60
) -> tuple[int, bytes]:
    import http.client

    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(str(endpoint))
        content_type = "application/json" if body.startswith(b"{") else "application/x-tar"
        connection.sendall(
            (
                f"{method} {path} HTTP/1.1\r\nHost: docker\r\n"
                f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            + body
        )
        response = http.client.HTTPResponse(connection)
        response.begin()
        return response.status, response.read()


def _prove_runtime(
    endpoint: Path,
    probe: Path,
    nonce: str,
    cli: str,
    executable_path: str,
    deadline: float | None = None,
) -> None:
    if deadline is None:
        deadline = time.monotonic() + _STARTUP_TIMEOUT

    def request(method: str, path: str, body: bytes = b"") -> tuple[int, bytes]:
        return _engine_request(endpoint, method, path, body, _startup_remaining(deadline, 60))

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as output:
        entry = tarfile.TarInfo("probe")
        binary = probe.read_bytes()
        entry.size, entry.mode = len(binary), 0o755
        output.addfile(entry, io.BytesIO(binary))
    status, result = request(
        "POST",
        "/images/create?fromSrc=-&repo=omnigent-sandbox-probe",
        archive.getvalue(),
    )
    if status != 200 or b'"error"' in result:
        raise RuntimeError(f"Docker probe image import failed: {result[-2000:]!r}")
    status, result = request(
        "POST",
        "/containers/create",
        json.dumps(
            {
                "Image": "omnigent-sandbox-probe",
                "Cmd": ["/probe", "--verify", nonce],
                "HostConfig": {"NetworkMode": "none"},
            }
        ).encode(),
    )
    if status != 201:
        raise RuntimeError(f"Docker runtime probe creation failed: {result[-2000:]!r}")
    identifier = json.loads(result)["Id"]
    status, result = request("POST", f"/containers/{identifier}/start")
    if status != 204:
        raise RuntimeError(f"Docker runtime probe start failed: {result[-2000:]!r}")
    status, result = request("POST", f"/containers/{identifier}/wait")
    if status != 200 or json.loads(result).get("StatusCode") != 0:
        _, logs = request("GET", f"/containers/{identifier}/logs?stdout=1&stderr=1")
        raise RuntimeError(f"Docker runtime probe failed: {result[-1000:]!r} {logs[-2000:]!r}")
    request("DELETE", f"/containers/{identifier}")
    environment = {
        "PATH": executable_path,
        "DOCKER_HOST": f"unix://{endpoint}",
        "DOCKER_CONFIG": str(endpoint.parent / "config"),
        "DOCKER_BUILDKIT": "1",
        "HOME": str(endpoint.parent / "config"),
    }
    for arguments in (
        [
            "run",
            "--network=none",
            "-d",
            "--name",
            "omnigent-profile-probe",
            "omnigent-sandbox-probe",
            "/probe",
            "--hold",
        ],
        ["exec", "omnigent-profile-probe", "/probe", "--verify", nonce],
        ["rm", "-f", "omnigent-profile-probe"],
    ):
        completed = subprocess.run(
            [cli, *arguments],
            env=environment,
            capture_output=True,
            timeout=_startup_remaining(deadline, 30),
        )
        if completed.returncode:
            raise RuntimeError(f"Docker exec profile probe failed: {completed.stderr[-3000:]!r}")
    context = endpoint.parent / "probe-context"
    context.mkdir()
    (context / "Dockerfile").write_text(
        "FROM omnigent-sandbox-probe\nRUN " + json.dumps(["/probe", "--verify", nonce]) + "\n"
    )
    completed = subprocess.run(
        [
            cli,
            "build",
            "--network=none",
            "--no-cache",
            "-t",
            "omnigent-sandbox-probe-built",
            ".",
        ],
        cwd=context,
        env=environment,
        capture_output=True,
        timeout=_startup_remaining(deadline, 60),
    )
    if completed.returncode:
        raise RuntimeError(
            f"Docker build profile probe failed: {completed.stderr[-3000:]!r} "
            f"{completed.stdout[-2000:]!r}"
        )
    shutil.rmtree(context)


def _reap(path: Path, descriptor: int) -> None:
    # Worker tree teardown also signals this helper before its owner exits.
    signal.signal(signal.SIGTERM, lambda *_arguments: None)
    settings = json.loads(path.read_text())
    try:
        select.select([descriptor], [], [])
    finally:
        os.close(descriptor)
    deadline = time.monotonic() + 10
    directories = [Path(value) for value in settings["cgroups"]]
    while any(
        directory.exists() and (directory / "cgroup.procs").read_text().strip()
        for directory in directories
    ):
        if time.monotonic() > deadline:
            raise RuntimeError("Docker sandbox processes survived service teardown")
        select.select([], [], [], 0.02)
    for directory in reversed(directories):
        with contextlib.suppress(FileNotFoundError):
            directory.rmdir()
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(path.parent)


def _watch_owner(
    owner: int,
    stopping: threading.Event,
    finished: threading.Event,
    endpoint: Path,
    engine_group: int,
    supervisor_group: int,
) -> None:
    # Startup probes can block in HTTP or CLI calls; cancellation must not wait for them.
    while not finished.is_set():
        if stopping.is_set() or select.select([owner], [], [], 0.1)[0]:
            with contextlib.suppress(OSError):
                endpoint.unlink(missing_ok=True)
            try:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(engine_group, signal.SIGKILL)
            finally:
                # Probe CLIs share the supervisor's private process group.
                os.killpg(supervisor_group, signal.SIGKILL)
            return


def _supervise(path: Path) -> None:
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_arguments: stopping.set())
    settings = json.loads(path.read_text())
    if sys.stdin.readline() != "start\n":
        return
    owner = os.pidfd_open(settings["owner"])
    logs: collections.deque[str] = collections.deque(maxlen=50)
    child: subprocess.Popen[str] | None = None
    proxy: DockerProxy | None = None
    finished = threading.Event()
    monitor: threading.Thread | None = None
    try:
        supervisor_pid = os.getpid()

        def parent_death() -> None:
            if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
                os._exit(126)
            if os.getppid() != supervisor_pid:
                os._exit(126)

        child = subprocess.Popen(
            settings["command"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
            preexec_fn=parent_death,
        )
        monitor = threading.Thread(
            target=_watch_owner,
            args=(owner, stopping, finished, Path(settings["client"]), child.pid, supervisor_pid),
            name="docker-owner-monitor",
        )
        monitor.start()

        def capture() -> None:
            assert child is not None and child.stdout is not None
            for line in child.stdout:
                logs.append(line[-2000:])

        threading.Thread(target=capture, daemon=True).start()
        startup_deadline = float(
            settings.get("startup_deadline", time.monotonic() + _STARTUP_TIMEOUT)
        )
        deadline = min(startup_deadline, time.monotonic() + 60)
        engine = Path(settings["engine"])
        while True:
            if stopping.is_set() or select.select([owner], [], [], 0)[0]:
                return
            if child.poll() is not None:
                raise RuntimeError("Private engine exited: " + "".join(logs)[-6000:])
            try:
                if (
                    _engine_request(
                        engine, "GET", "/_ping", b"", _startup_remaining(deadline, 60)
                    )[0]
                    == 200
                ):
                    break
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError("Private engine did not become ready: " + "".join(logs)[-6000:])
            select.select([owner], [], [], 0.1)
        proxy = DockerProxy(
            Path(settings["client"]),
            engine,
            DockerPolicy(SandboxPolicy.from_jsonable(settings["policy"]), Path(settings["cwd"])),
            Path(settings["admissions"]),
        )
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        _prove_runtime(
            Path(settings["client"]),
            Path(settings["probe"]),
            settings["nonce"],
            settings["docker"],
            settings["path"],
            startup_deadline,
        )
        print("ready", flush=True)
        while child.poll() is None:
            if stopping.is_set() or select.select([owner], [], [], 0.5)[0]:
                break
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error).replace("\n", " "), flush=True)
    finally:
        finished.set()
        if monitor is not None and monitor.ident is not None:
            monitor.join()
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()
        if child is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)
        os.close(owner)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--supervise":
        _supervise(Path(sys.argv[2]))
    elif len(sys.argv) == 4 and sys.argv[1] == "--reap":
        _reap(Path(sys.argv[2]), int(sys.argv[3]))
    else:
        raise SystemExit("Use Docker through an Omnigent sandbox execution environment")
