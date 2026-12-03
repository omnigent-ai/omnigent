"""Commands executed by the scripted model inside the real worker sandbox."""

import http.client
import json
import os
import socket
import subprocess
import sys
from pathlib import Path


def docker(*arguments):
    completed = subprocess.run(
        ["docker", *arguments],
        capture_output=True,
        text=True,
        timeout=100,
    )
    return completed.returncode, completed.stdout, completed.stderr


def successful(*arguments):
    code, stdout, stderr = docker(*arguments)
    assert code == 0, (arguments, code, stdout, stderr)
    return stdout + stderr


def api(method, target, body):
    encoded = json.dumps(body).encode() if not isinstance(body, bytes) else body
    endpoint = os.environ["DOCKER_HOST"].removeprefix("unix://")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect(endpoint)
        connection.sendall(
            (
                f"{method} {target} HTTP/1.1\r\nHost: docker\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + encoded
        )
        response = http.client.HTTPResponse(connection)
        response.begin()
        return response.status, response.read()


def build():
    if Path("base-image.tar").exists():
        successful("load", "-i", "base-image.tar")
        Path("base-image.tar").unlink()
    output = successful("build", "--no-cache", "-t", "cli-demo", ".")
    assert "PASSIVE_SANDBOX_PROFILE_ACTIVE" in output, output
    successful("run", "-d", "--name", "cli-holder", "cli-demo", "/security-probe", "--hold")
    Path("docker-endpoint.txt").write_text(os.environ["DOCKER_HOST"])
    print("BUILD_AND_DETACH_COMPLETE")


def verify():
    for arguments in (
        ("run", "--rm", "cli-demo"),
        ("run", "--rm", "--user", "1000:1000", "cli-demo"),
        ("run", "--rm", "-t", "cli-demo"),
        ("exec", "cli-holder", "/security-probe"),
        ("exec", "-t", "cli-holder", "/security-probe"),
    ):
        assert "PASSIVE_SANDBOX_PROFILE_ACTIVE" in successful(*arguments), arguments
    assert "PASSIVE_SANDBOX_PROFILE_ACTIVE" in successful("logs", "cli-holder")
    assert "omnigent" in successful("inspect", "--format", "{{.HostConfig.Runtime}}", "cli-holder")
    assert docker("run", "--rm", "cli-demo", "/security-probe", "--exit", "7")[0] == 7
    workspace = str(Path.cwd())
    mounted = successful(
        "run",
        "--rm",
        "-v",
        workspace + ":/work",
        "cli-demo",
        "sh",
        "-c",
        "cat /work/message.txt; printf live > /work/live-file.txt; "
        "cat /work/.secret 2>/dev/null || true",
    )
    assert "docker CLI boundary" in mounted, mounted
    assert "masked-workspace-canary" not in mounted, mounted
    assert Path("live-file.txt").read_text() == "live"
    successful(
        "run",
        "--rm",
        "-v",
        "cli-volume:/data",
        "cli-demo",
        "sh",
        "-c",
        "printf private-volume > /data/value",
    )
    assert (
        successful(
            "run", "--rm", "-v", "cli-volume:/data", "cli-demo", "cat", "/data/value"
        ).strip()
        == "private-volume"
    )
    configuration = json.loads(Path("inputs.json").read_text())
    if target := configuration["network_target"]:
        authority = target.removeprefix("http://").partition("/")[0]
        code, stdout, stderr = docker("pull", authority + "/blocked:latest")
        assert code != 0 and "network is unreachable" in stderr.lower(), (stdout, stderr)
        code, stdout, stderr = docker("run", "--rm", "cli-demo", "wget", "-qO-", "-T", "2", target)
        assert code != 0 and any(
            reason in stderr.lower()
            for reason in ("network is unreachable", "no route to host", "download timed out")
        ), (stdout, stderr)
    readonly = configuration["readonly"]
    code, _stdout, stderr = docker(
        "run",
        "--rm",
        "-v",
        readonly + ":/ro:rw",
        "cli-demo",
        "sh",
        "-c",
        "printf changed > /ro/original.txt",
    )
    assert code != 0 and "Read-only file system" in stderr, (code, stderr)
    for options, explanation in (
        (["--privileged"], "Privileged"),
        (["--cap-add", "SYS_ADMIN"], "CapAdd"),
        (["--security-opt", "seccomp=unconfined"], "SecurityOpt"),
        (["--pid", "host"], "PidMode"),
        (["--ipc", "host"], "IpcMode"),
        (["--network", "host"], "external networks"),
        (["--runtime", "runc"], "Runtime"),
        (["--device", "/dev/null"], "Devices"),
        (
            ["-p", "0.0.0.0::8080"],
            "Port publication requires sandbox network access"
            if configuration["network_target"]
            else "loopback",
        ),
        (["-v", configuration["outside"] + ":/outside"], "outside the sandbox"),
    ):
        code, stdout, stderr = docker("run", "--rm", *options, "cli-demo", "true")
        assert code != 0 and explanation in stderr, (options, code, stdout, stderr)
    code, _stdout, stderr = docker("exec", "--privileged", "cli-holder", "true")
    assert code != 0 and "Privileged" in stderr, (code, stderr)
    for field, value in (
        ("Privileged", True),
        ("Runtime", "runc"),
        ("CapAdd", ["ALL"]),
        ("SecurityOpt", ["apparmor=unconfined"]),
        ("ReadonlyPaths", []),
    ):
        status, response = api(
            "POST",
            "/v1.54/containers/create",
            {
                "Image": "cli-demo",
                "HostConfig": {field: value},
            },
        )
        assert status == 403 and field.encode() in response, (field, status, response)
    for method, route, body in (
        ("POST", "/volumes/create", {"DriverOpts": {"device": "/", "o": "bind"}}),
        ("POST", "/containers/create", b'{"HostConfig":{},"hostconfig":{"Privileged":true}}'),
        ("POST", "/containers/create", {"hostconfig": {"Privileged": True}}),
        ("POST", "/plugins/create", {}),
        ("POST", "/swarm/init", {}),
        ("POST", "/networks/create", {"Name": "unmanaged"}),
        ("POST", "/build?networkmode=host&version=2", b"archive"),
    ):
        status, response = api(method, route, body)
        assert status == 403, (route, status, response)
    successful("info")
    Path("result.txt").write_text("verified")
    print("RUN_EXEC_BINDS_VOLUMES_AND_API_DENIALS_COMPLETE")


if __name__ == "__main__":
    {"build": build, "verify": verify}[sys.argv[1]]()
