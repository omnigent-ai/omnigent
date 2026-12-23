"""Regression tests for the OpenShell host image and Kubernetes overlay."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _ROOT / "deploy/docker/Dockerfile"
_OVERLAY = _ROOT / "deploy/kubernetes/overlays/openshell"
_GATEWAY_SECRET = "openshell-gateway-config"


def _stage_instructions(stage: str) -> list[str]:
    text = _DOCKERFILE.read_text().replace("\\\n", " ")
    for body in re.split(r"^FROM\s", text, flags=re.MULTILINE)[1:]:
        lines = body.splitlines()
        if re.search(rf"\bAS\s+{stage}\s*$", lines[0]):
            stripped = (line.strip() for line in lines[1:])
            return [line for line in stripped if line and not line.startswith("#")]
    raise AssertionError(f"stage {stage!r} not found in {_DOCKERFILE}")


def _server_pod() -> dict:
    patch = yaml.safe_load((_OVERLAY / "deployment-patch.yaml").read_text())
    return patch["spec"]["template"]["spec"]


def _openshell_config() -> dict:
    server_config = yaml.safe_load((_OVERLAY / "server-config.yaml").read_text())["data"]
    return yaml.safe_load(server_config["config.yaml"])["sandbox"]["openshell"]


def test_host_image_venv_is_writable_by_openshell_sandbox_user() -> None:
    """OpenShell execs run as ``sandbox`` and pip-install Omnigent wheels into /opt/venv."""
    venv_writes: list[tuple[int, int]] = []
    ownership_grants: list[tuple[int, int]] = []
    # (instruction, offset) positions, so a chown chained before pip install does not count.
    for index, line in enumerate(_stage_instructions("host")):
        if re.match(r"COPY\b.*\s/opt/venv$", line):
            venv_writes.append((index, 0))
            if re.match(r"COPY\b.*--chown=(sandbox|1000660000)\b", line):
                ownership_grants.append((index, 0))
        elif re.match(r"RUN\b", line):
            venv_writes += [
                (index, match.start()) for match in re.finditer(r"\bpip install\b", line)
            ]
            ownership_grants += [
                (index, match.start())
                for match in re.finditer(
                    r"\bchown\b[^&;|]*\b(sandbox|1000660000)\b[^&;|]*\s/opt/venv\b", line
                )
            ]

    assert venv_writes
    assert ownership_grants and max(ownership_grants) >= max(venv_writes)


def test_host_openshell_image_runs_from_the_seeded_sandbox_home() -> None:
    """The Kubernetes driver copies /sandbox into a PVC as UID 10001; Landlock denies /opt."""
    builder = _stage_instructions("openshell-venv-builder")
    image = _stage_instructions("host-openshell")
    base = re.search(r"^FROM\s+(\S+)\s+AS\s+host-openshell\s*$", _DOCKERFILE.read_text(), re.M)
    env_lines = " ".join(line for line in image if line.startswith("ENV "))
    environment = dict(re.findall(r"\b(PATH|VIRTUAL_ENV)=\"?([^\s\"]+)", env_lines))

    assert any(line.startswith("RUN python -m venv /sandbox/.venv ") for line in builder)
    assert any(
        re.match(r"COPY --from=openshell-venv-builder --chown=sandbox\S* /sandbox/\.venv ", line)
        for line in image
    )
    assert environment["VIRTUAL_ENV"] == "/sandbox/.venv"
    assert environment["PATH"].split(":")[0] == "/sandbox/.venv/bin"
    assert "/opt/venv" not in environment["PATH"]
    # Inheriting the host venv's layers would ship a second, unused venv.
    assert base and not any(
        re.match(r"(COPY|RUN)\b.*\s/opt/venv\b", line) for line in _stage_instructions(base[1])
    )
    # Launcher execs use `bash -lc`, whose /etc/profile resets PATH before profile.d.
    assert any(
        "/sandbox/.venv/bin" in line and "/etc/profile.d/omnigent-venv.sh" in line
        for line in image
    )
    # host-base has no venv, so the bytecode precompile must run in each host target.
    assert not any("compileall" in line for line in _stage_instructions(base[1]))
    for target in ("host", "host-openshell"):
        assert any("compileall" in line for line in _stage_instructions(target))
    # useradd -m leaves /sandbox 0700, so UID 10001 could not copy it.
    assert any(re.search(r"\bchmod (755|a\+rx|a\+rX) /sandbox\b", line) for line in image)


def _server_sdk_config_home(container: dict) -> str:
    runtime = _stage_instructions("runtime")
    users = [line.split()[1] for line in runtime if line.startswith("USER ")]
    root_user = not users or users[-1] in ("root", "0")
    environment = {"HOME": "/root" if root_user else f"/home/{users[-1]}"}
    for line in runtime:
        if line.startswith("ENV "):
            environment.update(re.findall(r"\b(HOME|XDG_CONFIG_HOME)=\"?([^\s\"]+)", line))
    configmap = yaml.safe_load((_OVERLAY / "configmap-patch.yaml").read_text())["data"]
    environment.update(
        {key: configmap[key] for key in ("HOME", "XDG_CONFIG_HOME") if key in configmap}
    )
    environment.update({item["name"]: item.get("value") for item in container.get("env", [])})
    return environment.get("XDG_CONFIG_HOME") or f"{environment['HOME']}/.config"


def test_openshell_overlay_mounts_gateway_config_where_server_sdk_reads_it() -> None:
    """The server's SDK reads ``${XDG_CONFIG_HOME:-$HOME/.config}/openshell``."""
    pod = _server_pod()
    container = pod["containers"][0]
    gateway_volumes = {
        volume["name"]
        for volume in pod["volumes"]
        if volume.get("secret", {}).get("secretName") == _GATEWAY_SECRET
    }
    mount_paths = [
        mount["mountPath"]
        for mount in container["volumeMounts"]
        if mount["name"] in gateway_volumes
    ]

    assert mount_paths == [f"{_server_sdk_config_home(container)}/openshell"]


def test_openshell_overlay_gateway_secret_projects_gateway_metadata() -> None:
    """Secret keys cannot contain ``/``, so items place them under the configured gateway."""
    # Without a cluster name the SDK falls back to an active_gateway file.
    cluster = _openshell_config().get("cluster")
    assert cluster, "sandbox.openshell.cluster must name the mounted gateway"
    (secret,) = [
        volume["secret"]
        for volume in _server_pod()["volumes"]
        if volume.get("secret", {}).get("secretName") == _GATEWAY_SECRET
    ]
    projected = {item["key"]: item["path"] for item in secret.get("items", [])}

    assert projected == {
        "metadata.json": f"gateways/{cluster}/metadata.json",
        **{key: f"gateways/{cluster}/mtls/{key}" for key in ("ca.crt", "tls.crt", "tls.key")},
    }
    # Plaintext gateways have no mTLS keys; optional lets the pod start without them.
    assert secret["optional"] is True


@pytest.mark.parametrize(
    ("scheme", "mtls"),
    [("https", True), ("http", False)],
    ids=["https-mtls", "http-metadata-only"],
)
def test_server_sdk_resolves_the_projected_gateway(tmp_path, monkeypatch, scheme, mtls) -> None:
    """The SDK finds the selected gateway and any mTLS files where the Secret lands."""
    openshell = pytest.importorskip("openshell")
    pod = _server_pod()
    container = pod["containers"][0]
    (volume,) = [
        volume
        for volume in pod["volumes"]
        if volume.get("secret", {}).get("secretName") == _GATEWAY_SECRET
    ]
    (mount,) = [mount for mount in container["volumeMounts"] if mount["name"] == volume["name"]]
    secret_data = {
        "metadata.json": json.dumps({"gateway_endpoint": f"{scheme}://gateway.openshell.svc:8080"})
    }
    if mtls:
        secret_data.update(
            {
                "ca.crt": "test CA",
                "tls.crt": "test client certificate",
                "tls.key": "test client key",
            }
        )
    # Without items, the kubelet writes each key as a file named after it.
    items = volume["secret"].get("items") or [{"key": key, "path": key} for key in secret_data]
    mount_dir = tmp_path / mount["mountPath"].lstrip("/")
    # The optional volume skips listed keys that the Secret lacks.
    for item in (item for item in items if item["key"] in secret_data):
        projected = mount_dir / item["path"]
        projected.parent.mkdir(parents=True, exist_ok=True)
        projected.write_text(secret_data[item["key"]])
    config_home = tmp_path / _server_sdk_config_home(container).lstrip("/")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("OPENSHELL_GATEWAY", raising=False)
    resolved = {}

    class _ResolvedGateway(openshell.SandboxClient):
        def __init__(self, endpoint, *, tls=None, **_kwargs):
            resolved.update(endpoint=endpoint, tls=tls)

    _ResolvedGateway.from_active_cluster(cluster=_openshell_config().get("cluster"))

    assert resolved["endpoint"] == "gateway.openshell.svc:8080"
    if not mtls:
        assert resolved["tls"] is None
        return
    tls_files = (resolved["tls"].ca_path, resolved["tls"].cert_path, resolved["tls"].key_path)
    assert [Path(path).read_text() for path in tls_files] == [
        secret_data[key] for key in ("ca.crt", "tls.crt", "tls.key")
    ]


def test_openshell_overlay_allows_server_egress_to_in_cluster_gateway() -> None:
    """Egress is checked against the gateway pod's port after Service translation."""
    base = yaml.safe_load((_ROOT / "deploy/kubernetes/base/deployment.yaml").read_text())
    policy = yaml.safe_load((_OVERLAY / "gateway-networkpolicy.yaml").read_text())["spec"]
    gateway_namespace = {"kubernetes.io/metadata.name": "openshell"}

    assert policy["podSelector"]["matchLabels"].items() <= (
        base["spec"]["template"]["metadata"]["labels"].items()
    )
    assert any(
        {"protocol": "TCP", "port": 8080} in rule.get("ports", [])
        and any(
            peer.get("namespaceSelector") == {"matchLabels": gateway_namespace}
            for peer in rule.get("to", [])
        )
        for rule in policy["egress"]
    )


def test_openshell_overlay_forwards_runner_proxy_passthrough_into_sandboxes() -> None:
    """Runners only inherit the sandbox proxy when the host receives the passthrough list."""
    server_env = yaml.safe_load((_OVERLAY / "configmap-patch.yaml").read_text())["data"]
    passthrough = set(server_env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","))

    assert "OMNIGENT_RUNNER_ENV_PASSTHROUGH" in _openshell_config()["env"]
    assert {"HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"} <= passthrough
