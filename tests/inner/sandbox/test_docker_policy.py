"""Docker admission stays below the client and preserves the sandbox boundary."""

from __future__ import annotations

import copy
import errno
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.loader import _parse_os_env_sandbox_spec
from omnigent.inner.sandbox import SandboxPolicy, resolve_sandbox, with_additional_read_roots
from omnigent.sandbox.docker import DockerEnvironment
from omnigent.sandbox.docker_limits import DockerLimits
from omnigent.sandbox.docker_paths import docker_control_root
from omnigent.sandbox.docker_policy import DockerPolicy, strict_json
from omnigent.sandbox.docker_proxy import _admission_budget
from omnigent.sandbox.docker_runtime import (
    PAYLOAD_INIT,
    _open_beneath,
    pin_mounts,
    restrict_process,
    restrict_spec,
)
from omnigent.spec.parser import _parse_os_env_sandbox


def workload_policy(workspace: Path, *, writable: bool = True) -> SandboxPolicy:
    return SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[],
        write_roots=[workspace] if writable else [],
        write_files=[],
        allow_network=True,
        docker=True,
    )


@pytest.mark.parametrize("value", ["yes", 1, [], {}])
@pytest.mark.parametrize("parser", [_parse_os_env_sandbox, _parse_os_env_sandbox_spec])
def test_docker_setting_requires_a_boolean(value: object, parser) -> None:
    with pytest.raises(OmnigentError, match="docker must be a boolean"):
        parser({"type": "linux_bwrap", "docker": value})


@pytest.mark.parametrize("enabled", [True, False])
def test_single_file_agent_keeps_docker_during_spec_translation(
    tmp_path: Path, enabled: bool
) -> None:
    from omnigent.spec import load

    agent = tmp_path / "agent.yaml"
    agent.write_text(
        "name: docker-translation\nprompt: Test Docker.\n"
        "executor:\n  harness: openai-agents\n  model: gpt-5.4\nos_env:\n"
        "  type: caller_process\n  sandbox:\n"
        f"    type: linux_bwrap\n    docker: {str(enabled).lower()}\n"
    )
    spec = load(agent)
    assert spec.os_env is not None and spec.os_env.sandbox is not None
    assert spec.os_env.sandbox.docker is enabled


def test_docker_setting_parses_and_survives_policy_transport(tmp_path: Path) -> None:
    parsed = _parse_os_env_sandbox({"type": "linux_bwrap", "docker": True})
    assert parsed is not None and parsed.docker
    original = workload_policy(tmp_path)
    original.docker_client_dir = "/tmp/private/client"
    original.docker_cgroups = '{"unified":"/delegated"}'
    clone = with_additional_read_roots(original, [tmp_path / "framework"])
    decoded = SandboxPolicy.from_jsonable(clone.to_jsonable())
    assert decoded.docker
    assert decoded.docker_client_dir == original.docker_client_dir
    assert decoded.docker_cgroups == original.docker_cgroups


def test_docker_cannot_be_enabled_on_an_inactive_backend(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="active linux_bwrap"):
        resolve_sandbox(OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none", docker=True)), tmp_path)


def test_duplicate_json_fields_are_rejected_at_every_depth() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        strict_json(b'{"HostConfig":{"Privileged":true,"Privileged":false}}')


@pytest.mark.parametrize(
    "body",
    [
        b'{"HostConfig":{},"hostconfig":{"Privileged":true}}',
        b'{"HostConfig":{"LogConfig":{"type":"syslog","Type":"none"}}}',
    ],
)
def test_case_insensitive_duplicate_fields_match_the_engine_decoder(body: bytes) -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        strict_json(body)


@pytest.mark.parametrize(
    "target,payload",
    [
        ("/containers/create", {"hostconfig": {"Privileged": True}}),
        ("/containers/create", {"HostConfig": {"maskedpaths": []}}),
        ("/containers/create", {"HostConfig": {"LogConfig": {"type": "syslog"}}}),
        (
            "/containers/create",
            {
                "HostConfig": {
                    "Mounts": [
                        {
                            "Type": "volume",
                            "Target": "/work",
                            "volumeOptions": {"DriverConfig": {}},
                        },
                    ]
                }
            },
        ),
        ("/containers/example/exec", {"privileged": True}),
        ("/volumes/create", {"driverOpts": {"device": "/", "o": "bind"}}),
    ],
)
def test_alternate_field_spelling_cannot_bypass_admission(
    tmp_path: Path, target: str, payload: dict[str, object]
) -> None:
    with pytest.raises(ValueError):
        DockerPolicy(workload_policy(tmp_path), tmp_path).admit(
            "POST", target, json.dumps(payload).encode()
        )


def test_workloads_exclude_framework_grants_but_keep_mandatory_denials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.sandbox.docker.sys.platform", "linux")
    original = workload_policy(tmp_path)
    original.docker_workload = replace(original, docker=False).to_jsonable()
    framework = tmp_path / "framework"
    prepared = replace(
        with_additional_read_roots(original, [framework]),
        write_roots=[tmp_path, framework],
        credential_source_paths=[tmp_path / "credential"],
        deny_unix_socket_paths=[tmp_path / "control.sock"],
        mask_scan_skip_roots=[framework],
    )
    service = DockerEnvironment(prepared, tmp_path)
    assert framework not in (service.policy.read_roots or [])
    assert framework not in service.policy.write_roots
    assert framework in (service.policy.mask_paths or [])
    assert service.policy.credential_source_paths == [tmp_path / "credential"]
    assert service.policy.deny_unix_socket_paths == [tmp_path / "control.sock"]


def test_effective_network_denial_overrides_the_original_docker_workload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.sandbox.docker.sys.platform", "linux")
    original = workload_policy(tmp_path)
    original.docker_workload = replace(original, docker=False).to_jsonable()
    service = DockerEnvironment(replace(original, allow_network=False), tmp_path)
    assert not service.policy.allow_network


def test_model_relay_keeps_sdk_docker_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment

    monkeypatch.setattr("omnigent.sandbox.docker.sys.platform", "linux")
    environment = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="linux_bwrap", docker=True)),
        sandbox_policy=workload_policy(tmp_path),
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    access = Mock()
    access.protect_sources.side_effect = lambda policy, _cwd: policy
    try:
        environment.isolate_model_credentials(access)
        protected = environment.sandbox
        assert not protected.allow_network
        service = DockerEnvironment(protected, tmp_path)
        assert not service.policy.allow_network
    finally:
        environment.close()


@pytest.mark.parametrize("relation", ["self", "parent", "root", "child"])
def test_control_root_and_ancestors_cannot_be_recursively_exported(relation: str) -> None:
    control = docker_control_root()
    source = {
        "self": control,
        "parent": control.parent,
        "root": Path("/"),
        "child": control / "service",
    }[relation]
    policy = DockerPolicy(workload_policy(Path("/")), Path("/"))
    with pytest.raises(ValueError, match="control paths"):
        policy.bind(str(source), "/stolen", False)


@pytest.mark.parametrize("grant", ["workspace", "home", "ancestor"])
def test_sandboxes_without_docker_reserve_controls_before_a_service_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grant: str
) -> None:
    from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend

    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    (home / ".omnigent").mkdir(mode=0o775)
    (home / ".omnigent").chmod(0o775)
    monkeypatch.setattr("pwd.getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(home)))
    control = docker_control_root()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    write_root = {"workspace": workspace, "home": home, "ancestor": tmp_path}[grant]
    policy = replace(
        workload_policy(workspace),
        docker=False,
        bind_host_proc=False,
        write_roots=[write_root],
        cwd_allow_hidden=[".omnigent", ".omnigent-docker"],
    )
    arguments = BwrapSandboxBackend().wrap_launcher_argv(["/bin/true"], policy, workspace)
    for parent in (home,):
        occurrences = [arguments[i : i + 3] for i in range(len(arguments) - 2)]
        pinned = any(
            [flag, str(parent), str(parent)] in occurrences for flag in ("--bind", "--bind-try")
        )
        assert pinned == parent.is_relative_to(write_root)
    assert control.is_dir()
    assert control.stat().st_mode & 0o777 == 0o700
    index = arguments.index(str(control))
    assert arguments[index - 1] == "--tmpfs"
    assert arguments[index + 1 : index + 3] == ["--remount-ro", str(control)]


@pytest.mark.parametrize(
    "field,value",
    [
        ("Privileged", True),
        ("CapAdd", ["SYS_ADMIN"]),
        ("Runtime", "runc"),
        ("SecurityOpt", ["seccomp=unconfined"]),
        ("Devices", [{"PathOnHost": "/dev/fuse"}]),
        ("DeviceRequests", [{"Count": -1}]),
        ("PidMode", "host"),
        ("IpcMode", "host"),
        ("UsernsMode", "host"),
        ("MaskedPaths", []),
        ("ReadonlyPaths", []),
    ],
)
def test_raw_create_requests_cannot_add_host_authority(
    tmp_path: Path, field: str, value: object
) -> None:
    policy = DockerPolicy(workload_policy(tmp_path), tmp_path)
    body = json.dumps({"Image": "example", "HostConfig": {field: value}}).encode()
    with pytest.raises(ValueError):
        policy.admit("POST", "/v1.54/containers/create", body)


def test_create_forces_the_guard_and_preserves_a_readonly_workspace(tmp_path: Path) -> None:
    policy = DockerPolicy(workload_policy(tmp_path, writable=False), tmp_path)
    original = {"Image": "example", "HostConfig": {"Binds": [f"{tmp_path}:/work:rw"]}}
    _, body, mounts = policy.admit(
        "POST", "/v1.54/containers/create", json.dumps(original).encode()
    )
    created = json.loads(body)
    assert created["HostConfig"]["Runtime"] == "omnigent"
    assert created["HostConfig"]["SecurityOpt"] == ["no-new-privileges"]
    assert created["HostConfig"]["Binds"] == [f"{tmp_path}:/work:ro"]
    assert mounts == [{"source": str(tmp_path), "destination": "/work", "readonly": True}]
    assert original["HostConfig"]["Binds"] == [f"{tmp_path}:/work:rw"]


@pytest.mark.parametrize(
    "source,destination",
    [
        ("/outside", "/work"),
        ("/workspace/../outside", "/work"),
        ("relative", "/work"),
        ("/workspace", "/"),
        ("/workspace", "/.omnigent-runtime"),
        ("/workspace", "/work/../escape"),
    ],
)
def test_mount_admission_rejects_outside_and_reserved_paths(source: str, destination: str) -> None:
    workspace = Path("/workspace")
    policy = DockerPolicy(workload_policy(workspace), workspace)
    with pytest.raises(ValueError):
        policy.bind(source, destination, False)


@pytest.mark.parametrize(
    "target",
    [
        "/plugins/create",
        "/swarm/init",
        "/containers/example/update",
        "/networks/create",
        "/v1.54/containers/%63reate",
        "http://example.test/containers/create",
    ],
)
def test_unmanaged_authority_and_ambiguous_routes_are_rejected(
    tmp_path: Path, target: str
) -> None:
    policy = DockerPolicy(workload_policy(tmp_path), tmp_path)
    with pytest.raises(ValueError):
        policy.admit("POST", target, b"{}")


@pytest.mark.parametrize(
    "query", ["networkmode=host", "securityopt=seccomp%3Dunconfined", "version=1"]
)
def test_build_requests_cannot_choose_an_unmanaged_execution_path(
    tmp_path: Path, query: str
) -> None:
    policy = DockerPolicy(workload_policy(tmp_path), tmp_path)
    with pytest.raises(ValueError):
        policy.admit("POST", "/build?" + query, b"archive")


def test_port_publication_is_scoped_to_loopback(tmp_path: Path) -> None:
    policy = DockerPolicy(workload_policy(tmp_path), tmp_path)
    request = {"HostConfig": {"PortBindings": {"80/tcp": [{"HostPort": "8080"}]}}}
    _, body, _ = policy.admit("POST", "/containers/create", json.dumps(request).encode())
    assert json.loads(body)["HostConfig"]["PortBindings"]["80/tcp"][0]["HostIp"] == "127.0.0.1"
    request["HostConfig"]["PortBindings"]["80/tcp"][0]["HostIp"] = "0.0.0.0"
    with pytest.raises(ValueError, match="loopback"):
        policy.admit("POST", "/containers/create", json.dumps(request).encode())


def test_privileged_exec_and_volume_driver_options_are_rejected(tmp_path: Path) -> None:
    policy = DockerPolicy(workload_policy(tmp_path), tmp_path)
    with pytest.raises(ValueError, match="Privileged"):
        policy.admit("POST", "/containers/example/exec", b'{"Privileged":true}')
    with pytest.raises(ValueError, match="driver"):
        policy.admit("POST", "/volumes/create", b'{"DriverOpts":{"device":"/","o":"bind"}}')


def test_runtime_stacks_the_same_launcher_on_initial_and_exec_processes(tmp_path: Path) -> None:
    process = {
        "args": ["/bin/sh", "-c", "echo test"],
        "capabilities": {"effective": ["CAP_CHOWN", "CAP_NET_RAW"]},
    }
    specification = {
        "process": copy.deepcopy(process),
        "mounts": [],
        "linux": {
            "namespaces": [{"type": "pid"}, {"type": "mount"}],
            "seccomp": {"defaultAction": "SCMP_ACT_ERRNO"},
        },
    }
    restrict_spec(specification, tmp_path)
    restrict_process(process)
    assert specification["process"] == process
    assert process["args"] == [PAYLOAD_INIT, "/bin/sh", "-c", "echo test"]
    assert process["noNewPrivileges"] is True
    assert process["capabilities"]["effective"] == ["CAP_CHOWN"]
    assert specification["linux"]["seccomp"] == {"defaultAction": "SCMP_ACT_ERRNO"}
    assert "ro" in specification["mounts"][-1]["options"]


@pytest.mark.parametrize(
    "namespace", [{"type": "pid", "path": "/proc/1/ns/pid"}, {"type": "mount"}]
)
def test_runtime_requires_private_process_containment(
    tmp_path: Path, namespace: dict[str, str]
) -> None:
    with pytest.raises(ValueError, match="PID"):
        restrict_spec(
            {"process": {"args": ["true"]}, "linux": {"namespaces": [namespace]}}, tmp_path
        )


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux O_PATH is required")
def test_bind_pinning_refuses_a_workspace_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "engine-state"
    target.mkdir()
    (workspace / "source").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinks"):
        _open_beneath(workspace, workspace / "source")


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux O_PATH is required")
def test_pinned_bind_keeps_its_identity_after_a_source_replacement(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_text("approved")
    descriptor = _open_beneath(tmp_path, source)
    try:
        source.rename(tmp_path / "original")
        source.write_text("replacement")
        assert Path(f"/proc/self/fd/{descriptor}").read_text() == "approved"
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("relative_source", [".", "api.sock"])
def test_bind_pinning_refuses_a_replaced_granted_root_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_source: str
) -> None:
    # O_RDONLY preserves no-follow rejection on hosts without Linux O_PATH.
    if not hasattr(os, "O_PATH"):
        monkeypatch.setattr(os, "O_PATH", os.O_RDONLY, raising=False)
    workspace = tmp_path.resolve() / "workspace"
    granted = workspace / "sub" / "engine"
    granted.mkdir(parents=True)
    (granted / "api.sock").write_text("approved")
    service = tmp_path.resolve() / "service"
    (service / "engine").mkdir(parents=True)
    (service / "engine" / "api.sock").write_text("private engine endpoint")
    source = granted / relative_source
    descriptor = _open_beneath(granted, source)
    try:
        assert os.path.samestat(os.fstat(descriptor), source.stat())
    finally:
        os.close(descriptor)

    # The writable ancestor can change after the engine's filtered view is built.
    (workspace / "sub").rename(workspace / "original")
    (workspace / "sub").symlink_to(service, target_is_directory=True)
    with pytest.raises((ValueError, OSError)) as refused:
        _open_beneath(granted, source)
    if isinstance(refused.value, OSError):
        assert refused.value.errno == errno.ELOOP
    else:
        assert "symlinks" in str(refused.value)


@pytest.mark.parametrize(
    "root,source",
    [
        ("relative", "/workspace/source"),
        ("/workspace", "relative"),
        ("/workspace/../workspace", "/workspace/source"),
        ("/workspace", "/workspace/sub/../source"),
        ("/workspace", "/workspace-other/source"),
    ],
)
def test_bind_pinning_requires_absolute_paths_inside_the_admitted_root(
    root: str,
    source: str,
) -> None:
    with pytest.raises(ValueError):
        _open_beneath(Path(root), Path(source))


@pytest.mark.parametrize("approved", [True, False])
def test_init_mount_admits_only_the_configured_executable(tmp_path, monkeypatch, approved):
    from unittest.mock import Mock

    initialization = tmp_path / "tools/docker-init"
    initialization.parent.mkdir()
    initialization.write_text("trusted executable")
    source = initialization if approved else initialization.with_name("other-tool")
    private = tmp_path / "data"
    (private / "pins").mkdir(parents=True)
    specification = {
        "mounts": [{"type": "bind", "source": str(source), "destination": "/dev/init"}]
    }
    settings = {"roots": [], "data": str(private), "docker_init": str(initialization)}
    libc = Mock(unshare=Mock(return_value=0), mount=Mock(return_value=0))
    monkeypatch.setattr("omnigent.sandbox.docker_runtime.ctypes.CDLL", lambda *_a, **_kw: libc)
    opened = Mock(side_effect=lambda root, path: os.open(path, os.O_RDONLY))
    monkeypatch.setattr("omnigent.sandbox.docker_runtime._open_beneath", opened)
    if approved:
        pin_mounts(specification, settings, "builder-example", True)
        opened.assert_called_once_with(initialization, initialization)
        assert Path(specification["mounts"][0]["source"]).is_relative_to(private / "pins")
        libc.mount.assert_called_once()
    else:
        with pytest.raises(ValueError, match="no sandbox admission"):
            pin_mounts(specification, settings, "builder-example", True)
        opened.assert_not_called()
        libc.mount.assert_not_called()


def test_missing_resource_delegation_fails_before_starting_an_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OMNIGENT_DOCKER_CGROUPS", raising=False)
    monkeypatch.setattr("omnigent.sandbox.docker_limits._operator_delegation", lambda: None)
    monkeypatch.setattr("omnigent.sandbox.docker_limits._discover_delegation", lambda: None)

    def unavailable(_name):
        raise OSError("No service manager")

    monkeypatch.setattr("omnigent.sandbox.docker_limits._systemd_delegation", unavailable)
    with pytest.raises(OSError, match="delegated cgroups"):
        DockerLimits("service-example")


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux cgroup filesystems are required"
)
def test_regular_files_cannot_impersonate_cgroup_controllers(tmp_path: Path) -> None:
    (tmp_path / "cgroup.controllers").write_text("memory pids")
    with pytest.raises(OSError, match="real delegated cgroup"):
        DockerLimits("service-example", json.dumps({"unified": str(tmp_path)}))


@pytest.mark.parametrize("limit", ["record", "count", "bytes"])
def test_admission_metadata_is_bounded_even_when_container_state_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    _admission_budget(tmp_path, [])
    (tmp_path / "retained-container").write_text("[]")
    if limit == "count":
        monkeypatch.setattr("omnigent.sandbox.docker_proxy._MAX_ADMISSION_RECORDS", 1)
        mounts = []
    elif limit == "bytes":
        monkeypatch.setattr("omnigent.sandbox.docker_proxy._MAX_ADMISSION_BYTES", 3)
        mounts = []
    else:
        mounts = [{"source": "x" * 65536}]
    with pytest.raises(ValueError, match="metadata limit"):
        _admission_budget(tmp_path, mounts)
