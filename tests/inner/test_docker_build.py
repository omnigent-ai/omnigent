"""Guard opt-in diagnostics and unchanged startup across sandbox configuration transports."""

from __future__ import annotations

import builtins
import io
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.errors import OmnigentError
from omnigent.inner import bwrap_sandbox
from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.loader import _parse_os_env_sandbox_spec
from omnigent.inner.os_env_serialization import (
    decode_sandbox_spec,
    encode_os_env_spec,
    encode_sandbox_spec,
    resolve_harness_os_env,
)
from omnigent.inner.sandbox import SandboxPolicy, resolve_sandbox, with_additional_read_roots
from omnigent.inner.terminal import _clone_sandbox_spec
from omnigent.runtime.workflow import _serialize_os_env
from omnigent.sandbox.docker_build import BuildHost, docker_build_diagnostics, inspect_build_host
from omnigent.spec.parser import _parse_os_env_sandbox


# One grid covers transport loss, strict booleans and independently missing host authorities.
@pytest.mark.parametrize(
    "case",
    [
        "linux-absent",
        "linux-false",
        "linux-true",
        "darwin-absent",
        "darwin-false",
        "darwin-true",
        "string",
        "number",
        "null",
        "list",
        "backend",
        "user_namespaces",
        "subordinate_uids",
        "subordinate_gids",
        "newuidmap",
        "newgidmap",
        "apparmor_allowance",
        "snapshotters",
        "agent_budget",
        "launcher_verified",
        "host-files",
        "host-disabled",
        "host-missing",
        "host-unreadable-switch",
    ],
)
def test_docker_build_configuration(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = "os_env.sandbox.docker_build must be a boolean"
    if case in {"string", "number", "null", "list"}:
        invalid = {"string": "false", "number": 1, "null": None, "list": []}[case]
        raw = {"type": "linux_bwrap", "docker_build": invalid}
        for parse in (_parse_os_env_sandbox_spec, _parse_os_env_sandbox, decode_sandbox_spec):
            with pytest.raises((ValueError, OmnigentError), match=message):
                parse(raw)
        return

    if case.startswith(("linux-", "darwin-")):
        legacy = OSEnvSandboxSpec("linux_bwrap", ["/srv/project"])
        assert legacy.read_paths == ["/srv/project"] and legacy.docker_build is False
        platform, option = case.split("-")
        raw = {"type": "linux_bwrap" if platform == "linux" else "darwin_seatbelt"}
        if option != "absent":
            raw["docker_build"] = option == "true"
        expected = option == "true"
        for parse in (_parse_os_env_sandbox_spec, _parse_os_env_sandbox):
            sandbox = parse(raw)
            assert sandbox is not None and sandbox.docker_build is expected
            payload = encode_sandbox_spec(sandbox)
            assert ("docker_build" in payload) is expected
            assert decode_sandbox_spec(json.loads(json.dumps(payload))) == sandbox
            assert _clone_sandbox_spec(sandbox) == sandbox
            spec = OSEnvSpec(sandbox=sandbox)
            monkeypatch.setenv("TEST_BUILD_OS_ENV", _serialize_os_env(spec) or "")
            assert resolve_harness_os_env("TEST_BUILD_OS_ENV") == spec
            assert encode_os_env_spec(spec)["sandbox"] == payload
            if not expected:
                legacy_payload = asdict(spec)
                legacy_payload["sandbox"].pop("docker_build")
                assert _serialize_os_env(spec) == json.dumps(legacy_payload)
            policy = SandboxPolicy(
                backend_type=raw["type"],
                active=True,
                read_roots=None,
                write_roots=[],
                write_files=[],
                allow_network=True,
                docker_build=expected,
            )
            wire = policy.to_jsonable()
            assert ("docker_build" in wire) is expected
            restored = SandboxPolicy.from_jsonable(json.loads(json.dumps(wire)))
            assert with_additional_read_roots(restored, [tmp_path]).docker_build is expected
            reasons = docker_build_diagnostics(BuildHost(platform, raw["type"]))
            assert ("Docker builds require Linux; use a Linux runner." in reasons) is (
                platform != "linux"
            )
        if platform == "linux" and expected:
            # Resolve policy against fixed platform and binary-discovery observations.
            monkeypatch.setattr(bwrap_sandbox, "os", SimpleNamespace(name="posix"))
            monkeypatch.setattr(bwrap_sandbox, "sys", SimpleNamespace(platform="linux"))
            monkeypatch.setattr(
                bwrap_sandbox, "shutil", SimpleNamespace(which=lambda _: "/usr/bin/bwrap")
            )
            resolved = resolve_sandbox(OSEnvSpec(sandbox=sandbox), tmp_path)
            assert resolved.active and resolved.docker_build
            assert "This release does not include a Docker build engine." in caplog.text
        return

    host = BuildHost(
        "linux", "linux_bwrap", True, True, True, True, True, True, ("native",), True, True
    )
    missing = {
        "backend": "Docker builds require sandbox.type=linux_bwrap.",
        "user_namespaces": (
            "Unprivileged user namespaces are disabled or unverified; "
            "ask the administrator to allow them for the trusted runner."
        ),
        "subordinate_uids": (
            "No subordinate UID range was found for the runner; "
            "ask the administrator to allocate /etc/subuid entries."
        ),
        "subordinate_gids": (
            "No subordinate GID range was found for the runner; "
            "ask the administrator to allocate /etc/subgid entries."
        ),
        "newuidmap": (
            "newuidmap is missing or not confirmed usable from metadata; "
            "a trusted mapper and a permitted privilege transition are required."
        ),
        "newgidmap": (
            "newgidmap is missing or not confirmed usable from metadata; "
            "a trusted mapper and a permitted privilege transition are required."
        ),
        "apparmor_allowance": (
            "AppArmor user-namespace permission is restricted or unverified; "
            "a loaded allowance for the trusted build launcher is required."
        ),
        "snapshotters": (
            "Snapshot storage is unverified; a usable overlayfs, fuse-overlayfs "
            "or native store must be established before builds can run."
        ),
        "agent_budget": (
            "No verified delegated cgroup v2 agent budget is attached; "
            "the runner must provide shared CPU, memory and process accounting."
        ),
        "launcher_verified": (
            "Trusted build launcher permissions are unverified; "
            "an attested launcher is required before builds can run."
        ),
    }
    engine = "This release does not include a Docker build engine."
    assert docker_build_diagnostics(host) == (engine,)
    if case in missing:
        value = "none" if case == "backend" else () if case == "snapshotters" else False
        assert docker_build_diagnostics(replace(host, **{case: value})) == (missing[case], engine)
        return

    fixture = {
        "etc/passwd": "runner:x:1000:1000::/nonexistent:/bin/sh\n",
        "proc/sys/user/max_user_namespaces": "1024",
        "proc/sys/kernel/unprivileged_userns_clone": "1",
        "proc/sys/kernel/apparmor_restrict_unprivileged_userns": "0",
        "proc/self/status": "NoNewPrivs:\t0\n",
        "etc/subuid": "runner:100000:65536\n",
        "etc/subgid": "1000:100000:65536\n",
    }
    if case == "host-disabled":
        fixture["proc/sys/kernel/unprivileged_userns_clone"] = "0"
        fixture["proc/sys/kernel/apparmor_restrict_unprivileged_userns"] = "1"
    if case == "host-missing":
        fixture = {}
    for name, value in fixture.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)
    if case == "host-unreadable-switch":
        target = tmp_path / "proc/sys/kernel/apparmor_restrict_unprivileged_userns"
        target.unlink()
        target.mkdir()
    observed = inspect_build_host(
        "linux_bwrap",
        root=tmp_path,
        platform="linux",
        uid=1000,
        search_path="/usr/bin",
    )
    assert observed.user_namespaces is (case not in {"host-disabled", "host-missing"})
    assert observed.subordinate_uids is (case != "host-missing")
    assert observed.subordinate_gids is (case != "host-missing")
    assert observed.apparmor_allowance is (case in {"host-files", "host-missing"})
    assert not observed.newuidmap and not observed.newgidmap
    assert not observed.agent_budget and not observed.snapshotters
    assert not observed.launcher_verified
    assert engine in docker_build_diagnostics(observed)


# Disabled builds must not read account-home prerequisites at startup.
@pytest.mark.parametrize("boundary", ["portable", "process"])
def test_docker_build_off_keeps_startup_reads(
    boundary: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if boundary == "process":
        if not sys.platform.startswith("linux") or shutil.which("bwrap") is None:
            pytest.skip("Requires Linux and bwrap")
        import pwd

        account = pwd.getpwuid(os.getuid())
        monkeypatch.setattr(
            pwd,
            "getpwuid",
            lambda uid: pwd.struct_passwd((*account[:5], str(home), account.pw_shell)),
        )
    else:
        monkeypatch.setattr(bwrap_sandbox, "os", SimpleNamespace(**{**vars(os), "name": "posix"}))
        monkeypatch.setattr(bwrap_sandbox, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(
            bwrap_sandbox, "shutil", SimpleNamespace(which=lambda _: "/usr/bin/bwrap")
        )
    home = tmp_path / "unsafe-home"
    home.mkdir(mode=0o777)
    home.chmod(0o555)
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reads: list[str] = []

    def recorder(operation: Callable[..., object]):
        def record(file: object, *args: object, **kwargs: object):
            if isinstance(file, (str, os.PathLike)):
                reads.append(os.fspath(file))
            return operation(file, *args, **kwargs)

        return record

    for module, name in (
        (io, "open"),
        (builtins, "open"),
        (os, "open"),
        (os, "stat"),
        (os, "lstat"),
        (os, "access"),
    ):
        operation = recorder(getattr(module, name))
        monkeypatch.setattr(module, name, operation)
        if boundary == "portable" and module is os:
            monkeypatch.setattr(bwrap_sandbox.os, name, operation)
    policies = []
    launches = []
    for parse in (_parse_os_env_sandbox_spec, _parse_os_env_sandbox):
        for raw in ({"type": "linux_bwrap"}, {"type": "linux_bwrap", "docker_build": False}):
            spec = OSEnvSpec(sandbox=parse(raw))
            legacy_payload = asdict(spec)
            legacy_payload["sandbox"].pop("docker_build")
            assert _serialize_os_env(spec) == json.dumps(legacy_payload)
            policy = resolve_sandbox(spec, workspace)
            policies.append(policy.to_jsonable())
            launches.append(
                BwrapSandboxBackend().wrap_launcher_argv(["/bin/true"], policy, workspace)
            )
    assert all(policy == policies[0] for policy in policies)
    assert all(launch == launches[0] for launch in launches)
    assert all("docker_build" not in policy for policy in policies)
    assert not any(
        str(home) in name
        or name.startswith(("/proc/sys/", "/etc/sub"))
        or name in {"/etc/passwd", "/proc/self/status"}
        for name in reads
    )
    assert "Docker builds are unavailable" not in caplog.text
    if boundary == "process":
        started = subprocess.run(launches[0], capture_output=True, text=True, timeout=30)
        assert started.returncode == 0, started.stderr


@pytest.mark.parametrize(
    "case",
    [
        "safe",
        "owner",
        "setuid",
        "execute",
        "group-write",
        "world-write",
        "directory",
        "fifo",
        "no-new-privs",
        "unknown-privs",
    ],
)
def test_mapping_helper_metadata(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("Mapping-helper filesystem metadata targets Linux")
    helper = tmp_path / "usr/bin/newuidmap"
    helper.parent.mkdir(parents=True)
    if case == "directory":
        helper.mkdir()
    elif case == "fifo":
        os.mkfifo(helper)
    else:
        helper.touch()
    mode = {
        "setuid": 0o755,
        "execute": 0o4754,
        "group-write": 0o4775,
        "world-write": 0o4757,
    }.get(case, 0o4755)
    helper.chmod(mode)
    status = tmp_path / "proc/self/status"
    status.parent.mkdir(parents=True)
    if case != "unknown-privs":
        status.write_text("NoNewPrivs:\t" + ("1" if case == "no-new-privs" else "0") + "\n")
    observe = Path.stat

    def metadata(path, *args, **kwargs):
        info = observe(path, *args, **kwargs)
        if path == helper:
            fields = list(info)
            fields[4] = 1000 if case == "owner" else 0
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "stat", metadata)
    host = inspect_build_host(
        "linux_bwrap",
        root=tmp_path,
        platform="linux",
        uid=1000,
        account="runner",
        search_path="/usr/bin",
    )
    assert host.newuidmap is (case == "safe")
    assert not host.newgidmap
