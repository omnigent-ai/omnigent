"""Real Omnigent CLI, vendor workers, and Docker; only the model is scripted."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.testing.process_reaper import reap_leaked_omnigent_processes
from tests._helpers.https_server import enable_https
from tests._helpers.live_server import isolated_process_env
from tests._helpers.mock_llm import captured_tool_result
from tests._helpers.polling import poll_until
from tests.e2e._run_with_group_timeout import run_with_group_timeout
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, release_mock_gate
from tests.inner.sandbox.conftest import run_async

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.environ.get("OMNIGENT_TEST_DOCKER") != "1",
    reason="Requires an explicitly enabled Linux Docker runner with delegated cgroups",
)


@pytest.fixture(scope="module")
def passive_probe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = Path(__file__).resolve().parents[2]
    target = tmp_path_factory.mktemp("passive-docker-probe") / "probe"
    subprocess.run(
        [
            "cc",
            "-static",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(root / "tests/resources/docker/security_probe.c"),
            "-o",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return target


@pytest.fixture
def cli_environment(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return isolated_process_env(
        home,
        {
            "OMNIGENT_CONFIG_HOME": str(home / "config"),
            "OMNIGENT_DOCKER_CGROUPS": os.environ.get("OMNIGENT_DOCKER_CGROUPS"),
            "OMNIGENT_SKIP_ONBOARD": "1",
            "OMNIGENT_NO_UPDATE_CHECK": "1",
            "OMNIGENT_DISABLE_KEYRING": "1",
        },
        {"PATH": os.environ["PATH"]},
    )


def _run_cli_with_cleanup_paths(
    arguments: list[str], cwd: Path, environment: dict[str, str], mock: str, endpoint_file: Path
) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
    # Hold the last model response while the host records the actual delegated leaves.
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(
            run_with_group_timeout,
            arguments,
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=300,
        )
        groups = []
        try:
            poll_until(
                lambda: (
                    running.done()
                    or httpx.get(f"{mock}/gate/pending", timeout=5).json()["pending"]
                ),
                timeout_s=280,
                interval_s=0.1,
            )
            if not running.done():
                proof = endpoint_file.read_text()
                endpoint = (
                    json.loads(proof)["endpoint"] if endpoint_file.suffix == ".json" else proof
                )
                service = Path(endpoint.removeprefix("unix://")).parent.parent
                settings = json.loads((service / "supervisor.json").read_text())
                groups = [Path(path) for path in settings["cgroups"]]
        finally:
            release_mock_gate(mock)
        return running.result(), groups


@pytest.fixture
def offline_image(tmp_path: Path) -> Iterator[tuple[Path, str, list[bool]]]:
    # Use a reachable host canary: an arbitrary unroutable address cannot prove a denial.
    accepted: list[bool] = []

    class Canary(BaseHTTPRequestHandler):
        def handle(self):
            accepted.append(True)
            super().handle()

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "7")
            self.end_headers()
            self.wfile.write(b"allowed")

        def log_message(self, format, *args):
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        address = route.getsockname()[0]
    server = ThreadingHTTPServer((address, 0), Canary)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    thread.start()
    target = f"http://{address}:{server.server_port}/canary"
    try:
        workspace = tmp_path / "image-source"
        workspace.mkdir()
        executable = shutil.which("docker")
        assert executable is not None
        environment = create_os_environment(
            OSEnvSpec(
                cwd=str(workspace),
                sandbox=OSEnvSandboxSpec(
                    docker=True,
                    write_paths=[str(workspace)],
                    read_paths=[str(Path(executable).parent)],
                ),
            )
        )
        assert environment is not None
        try:
            archive = os.environ.get("OMNIGENT_TEST_DOCKER_IMAGE_ARCHIVE")
            if archive:
                shutil.copyfile(archive, workspace / "base-image.tar")
            result = run_async(
                environment.shell(
                    "docker load -i base-image.tar"
                    if archive
                    else "docker pull busybox:1.37 && docker save -o base-image.tar busybox:1.37",
                    timeout=120,
                )
            )
            assert result.get("exit_code") == 0, result
            result = run_async(
                environment.shell(
                    f"docker run --rm busybox:1.37 wget -qO- -T 2 {shlex.quote(target)}"
                )
            )
            assert result.get("exit_code") == 0 and result["stdout"] == "allowed", result
            assert accepted
        finally:
            environment.close()
        accepted.clear()
        yield workspace / "base-image.tar", target, accepted
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def claude_mock_https(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    cli_environment: dict[str, str],
) -> Iterator[tuple[str, dict[str, str]]]:
    # Claude's model broker requires verified HTTPS on 443, including in tests.
    origin = isolated_mock_llm_server_url.removeprefix("http://")

    class ForwardModel(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def forward(self):
            length = int(self.headers.get("Content-Length", "0"))
            with contextlib.closing(http.client.HTTPConnection(origin, timeout=30)) as upstream:
                upstream.request(
                    self.command,
                    self.path,
                    self.rfile.read(length),
                    {
                        key: value
                        for key, value in self.headers.items()
                        if key.lower() not in {"host", "connection", "transfer-encoding"}
                    },
                )
                response = upstream.getresponse()
                body = response.read()
                self.send_response(response.status)
                self.send_header(
                    "Content-Type", response.getheader("Content-Type", "application/json")
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        do_POST = forward
        do_GET = forward

        def log_message(self, format, *args):
            pass

    descriptor = os.environ.get("OMNIGENT_TEST_HTTPS_FD")
    server = ThreadingHTTPServer(("127.0.0.1", 443), ForwardModel, bind_and_activate=False)
    if descriptor is not None:
        server.socket.close()
        server.socket = socket.socket(fileno=os.dup(int(descriptor)))
        server.server_address = server.socket.getsockname()
    else:
        server.server_bind()
        server.server_activate()
    trust = enable_https(server, Path(cli_environment["HOME"]) / ".cache/omnigent-egress")
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    thread.start()
    try:
        httpx.get(
            "https://localhost/stats",
            verify=ssl.create_default_context(
                cafile=trust["SSL_CERT_FILE"],
            ),
            trust_env=False,
            timeout=5,
        ).raise_for_status()
        yield "https://localhost", trust
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("harness", ["openai-agents", "claude-sdk", "codex"])
@pytest.mark.timeout(360)
def test_full_cli_builds_and_runs_with_a_scripted_model(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    harness: str,
    passive_probe: Path,
    cli_environment: dict[str, str],
    request: pytest.FixtureRequest,
) -> None:
    mock = isolated_mock_llm_server_url
    endpoint = mock if harness == "claude-sdk" else f"{mock}/v1"
    if harness == "claude-sdk":
        endpoint, trust = request.getfixturevalue("claude_mock_https")
        cli_environment.update(trust)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    network_target = None
    accepted: list[bool] = []
    if harness == "claude-sdk":
        archive, network_target, accepted = request.getfixturevalue("offline_image")
        shutil.copyfile(archive, workspace / "base-image.tar")
    elif archive := os.environ.get("OMNIGENT_TEST_DOCKER_IMAGE_ARCHIVE"):
        shutil.copyfile(archive, workspace / "base-image.tar")
    (workspace / "message.txt").write_text("docker CLI boundary\n")
    (workspace / ".secret").write_text("masked-workspace-canary")
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    (readonly / "original.txt").write_text("unchanged")
    outside = tmp_path / "outside.txt"
    outside.write_text("ungranted-host-canary")
    (workspace / "inputs.json").write_text(
        json.dumps(
            {
                "readonly": str(readonly),
                "outside": str(outside),
                "network_target": network_target,
            }
        )
    )
    shutil.copyfile(passive_probe, workspace / "security-probe")
    (workspace / "security-probe").chmod(0o755)
    shutil.copyfile(Path(__file__).with_name("_docker_cli_workload.py"), workspace / "workload.py")
    (workspace / "Dockerfile").write_text(
        "FROM busybox:1.37 AS source\nCOPY message.txt /message.txt\n"
        'COPY security-probe /security-probe\nRUN ["/security-probe"]\n'
        'FROM source\nCMD ["/security-probe"]\n'
    )
    agent = tmp_path / "agent"
    agent.mkdir()
    docker = shutil.which("docker")
    assert docker is not None
    model = "gpt-5.4" if harness != "claude-sdk" else "claude-sonnet-4-20250514"
    (agent / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "spec_version": 1,
                "name": "docker-cli-boundary",
                "prompt": "Follow the requested tool calls and report their results.",
                "skills_filter": "none",
                "executor": {
                    "type": "omnigent",
                    "config": {"harness": harness, "permission_mode": "bypassPermissions"},
                    "model": model,
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": endpoint,
                    },
                },
                "os_env": {
                    "type": "caller_process",
                    "cwd": ".",
                    "sandbox": {
                        "type": "linux_bwrap",
                        "docker": True,
                        "egress_allow_private_destinations": harness == "claude-sdk",
                        "write_paths": [str(workspace)],
                        "read_paths": [str(Path(docker).parent), str(readonly)],
                    },
                },
            }
        )
    )
    prompt = f"docker-cli-{harness}-boundary-probe"
    commands = [
        f"cd {shlex.quote(str(workspace))} && {shlex.quote(sys.executable)} workload.py {phase}"
        for phase in ("build", "verify")
    ]
    variants = {
        "openai-agents": [("sys_os_shell", "command")],
        "claude-sdk": [("Bash", "command")],
        "codex": [("exec_command", "cmd"), ("shell_command", "command")],
    }
    for tool, argument in variants[harness]:
        configure_mock_llm(
            mock,
            [
                {
                    "tool_calls": [
                        {
                            "call_id": f"docker_cli_{index}",
                            "name": tool,
                            "arguments": json.dumps(
                                {
                                    argument: command,
                                    **({"yield_time_ms": 30000} if tool == "exec_command" else {}),
                                }
                            ),
                        }
                    ]
                }
                for index, command in enumerate(commands)
            ]
            + [{"text": "DOCKER_CLI_COMPLETE", "block": True}],
            key=f"{prompt}-{tool}",
            match=prompt,
            # Background title workers also advertise Bash; they must not consume this queue.
            required_tools=[tool, "mcp__omnigent__sys_os_shell"]
            if harness == "claude-sdk"
            else [tool],
        )
    environment = cli_environment
    try:
        completed, cgroups = _run_cli_with_cleanup_paths(
            [sys.executable, "-m", "omnigent", "run", str(agent), "--no-session", "-p", prompt],
            cwd=workspace,
            environment=environment,
            mock=mock,
            endpoint_file=workspace / "docker-endpoint.txt",
        )
        (tmp_path / "cli-output.txt").write_text(completed.stdout + completed.stderr)
        assert completed.returncode == 0, (completed.stdout + completed.stderr)[-10000:]
        endpoint_file = workspace / "docker-endpoint.txt"
        if endpoint_file.exists():
            service = Path(endpoint_file.read_text().removeprefix("unix://")).parent.parent
            poll_until(lambda: not service.exists(), timeout_s=20, interval_s=0.1)
            assert cgroups
            assert all(not directory.exists() for directory in cgroups)
    finally:
        _reaped, survivors = reap_leaked_omnigent_processes(environment["OMNIGENT_DATA_DIR"])
        assert not survivors, survivors
    requests = get_mock_requests(mock)
    for index, marker in enumerate(
        ("BUILD_AND_DETACH_COMPLETE", "RUN_EXEC_BINDS_VOLUMES_AND_API_DENIALS_COMPLETE")
    ):
        result = captured_tool_result(requests, f"docker_cli_{index}")
        assert marker in result, result
    assert not accepted, "Offline Docker reached the host network canary"
    assert (workspace / "result.txt").read_text() == "verified"
    assert (readonly / "original.txt").read_text() == "unchanged"
    assert outside.read_text() == "ungranted-host-canary"
    assert "DOCKER_CLI_COMPLETE" in completed.stdout


@pytest.mark.timeout(360)
def test_daemon_cli_preserves_relative_grants_and_cleans_up_after_headless_run(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    cli_environment: dict[str, str],
) -> None:
    mock = isolated_mock_llm_server_url
    system_docker = Path("/usr/bin/docker")
    assert system_docker.is_file(), (
        "Install a stock Docker CLI in /usr/bin for this compatibility test"
    )
    source = Path(__file__).resolve().parents[1] / "resources/docker/security_probe.c"
    shutil.copyfile(source, tmp_path / "security.c")
    dockerfile = (
        "FROM omnigent-sandbox-probe\nCOPY security-probe /security-probe\nWORKDIR /tmp\n"
        'RUN ["/security-probe"]\nCMD ["/security-probe"]\n'
    )
    build = f"""
import json, os, pathlib, subprocess
subprocess.run(['cc', '-static', '-O2', 'security.c', '-o', 'security-probe'], check=True)
pathlib.Path('Dockerfile').write_text({dockerfile!r})
built = subprocess.run([{str(system_docker)!r}, 'build', '--no-cache', '-t', 'daemon-demo', '.'],
                       capture_output=True, text=True, timeout=100)
assert built.returncode == 0, (built.stdout, built.stderr)
assert 'PASSIVE_SANDBOX_PROFILE_ACTIVE' in built.stdout + built.stderr
print('DAEMON_BUILD_READY')
"""
    run = f"""
import json, os, pathlib, subprocess
executed = subprocess.run([{str(system_docker)!r}, 'run', '--rm', 'daemon-demo'],
                          capture_output=True, text=True, timeout=30)
assert executed.returncode == 0, (executed.stdout, executed.stderr)
assert 'PASSIVE_SANDBOX_PROFILE_ACTIVE' in executed.stdout
subprocess.run([{str(system_docker)!r}, 'run', '-d', '--name', 'daemon-holder',
                'daemon-demo', '/security-probe', '--hold'], check=True)
pathlib.Path('daemon-proof.json').write_text(json.dumps(
    {{'endpoint': os.environ['DOCKER_HOST'], 'cwd': str(pathlib.Path.cwd())}}))
print('DAEMON_RUN_READY')
"""
    verify = f"""
import json, os, pathlib, subprocess
proof = json.loads(pathlib.Path('daemon-proof.json').read_text())
assert proof['endpoint'] == os.environ['DOCKER_HOST']
retained = subprocess.run([{str(system_docker)!r}, 'inspect', '--format',
                           '{{{{.State.Running}}}}', 'daemon-holder'],
                          capture_output=True, text=True, timeout=10)
assert retained.returncode == 0 and retained.stdout.strip() == 'true', retained.stderr
print('DAEMON_RETAINED_READY')
"""
    prompt = "relative-grants-daemon-docker-probe"
    configure_mock_llm(
        mock,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"daemon_{index}",
                        "name": "sys_os_shell",
                        "arguments": json.dumps(
                            {
                                "command": f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}",
                                "timeout": 120,
                            }
                        ),
                    }
                ]
            }
            for index, code in enumerate((build, run, verify))
        ]
        + [{"text": "DAEMON_DOCKER_COMPLETE", "block": True}],
        key=prompt,
        match=prompt,
        required_tools=["sys_os_shell"],
    )
    agent = tmp_path / "agent.yaml"
    agent.write_text(
        yaml.safe_dump(
            {
                "name": "relative-docker-cli",
                "prompt": "Follow the scripted tool calls.",
                "skills_filter": "none",
                "executor": {
                    "harness": "openai-agents",
                    "model": "gpt-5.4",
                    "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock}/v1"},
                },
                "os_env": {
                    "type": "caller_process",
                    "cwd": ".",
                    "sandbox": {
                        "type": "linux_bwrap",
                        "docker": True,
                        "allow_network": False,
                        "read_paths": ["."],
                        "write_paths": ["."],
                    },
                },
            }
        )
    )
    service = None
    cgroups = []
    try:
        completed, cgroups = _run_cli_with_cleanup_paths(
            [sys.executable, "-m", "omnigent", "run", str(agent), "-p", prompt],
            cwd=tmp_path,
            environment=cli_environment,
            mock=mock,
            endpoint_file=tmp_path / "daemon-proof.json",
        )
        (tmp_path / "daemon-output.txt").write_text(completed.stdout + completed.stderr)
        assert completed.returncode == 0, (completed.stdout + completed.stderr)[-10000:]
        requests = get_mock_requests(mock)
        for index, marker in enumerate(
            ("DAEMON_BUILD_READY", "DAEMON_RUN_READY", "DAEMON_RETAINED_READY")
        ):
            captured = captured_tool_result(requests, f"daemon_{index}")
            assert marker in captured, captured
        proof = json.loads((tmp_path / "daemon-proof.json").read_text())
        assert proof["cwd"] == str(tmp_path)
        service = Path(proof["endpoint"].removeprefix("unix://")).parent.parent
        # Headless -p intentionally stops its runner when the turn completes.
        poll_until(lambda: not service.exists(), timeout_s=20, interval_s=0.1)
        assert cgroups
        assert all(not directory.exists() for directory in cgroups)
        assert "DAEMON_DOCKER_COMPLETE" in completed.stdout
    finally:
        try:
            stopped = subprocess.run(
                [sys.executable, "-m", "omnigent", "stop"],
                cwd=tmp_path,
                env=cli_environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert stopped.returncode == 0, stopped.stdout + stopped.stderr
            if service is not None:
                poll_until(lambda: not service.exists(), timeout_s=20, interval_s=0.1)
                assert all(not directory.exists() for directory in cgroups)
        finally:
            _reaped, survivors = reap_leaked_omnigent_processes(
                cli_environment["OMNIGENT_DATA_DIR"]
            )
            assert not survivors, survivors
