"""Guard OCI privilege policy and namespace admission before dormant builder activation."""

from __future__ import annotations

import errno
import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.inner.egress.ca import ensure_ca, ensure_ca_bundle
from omnigent.sandbox.build_oci_guard import (
    _RUNC_SHA256,
    _RUNC_SIZE,
    _open_runtime,
    guard_arguments,
)
from omnigent.sandbox.build_policy import (
    daemon_configuration,
    harden_oci_spec,
    harden_payload_process,
)
from omnigent.sandbox.build_tools import PINNED_RELEASES

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Build policy targets Linux")


# Security grids guard namespace confusion and RUN/exec privilege escalation.
@pytest.mark.parametrize("case", ["run", "exec", "hooks", "joined-pid", "no-pid", "frontends"])
def test_builder_policy(case: str) -> None:
    limits = [{"type": "RLIMIT_NOFILE", "soft": 64, "hard": 64}]
    process = {
        "args": ["/bin/true"],
        "noNewPrivileges": False,
        "capabilities": {"bounding": ["CAP_SYS_ADMIN"]},
        "rlimits": [{"type": "RLIMIT_NOFILE", "soft": 999999, "hard": 999999}],
    }
    spec = {"process": process, "linux": {"namespaces": [{"type": "pid"}, {"type": "mount"}]}}
    if case == "frontends":
        config = tomllib.loads(
            daemon_configuration(
                Path("/builder/state"),
                Path("/builder/ipc/buildkitd.sock"),
                Path("/tools/guard"),
                "native",
            )
        )
        assert config["insecure-entitlements"] == []
        assert config["frontend"] == {
            "dockerfile.v0": {"enabled": True},
            "gateway.v0": {"enabled": False},
        }
        assert config["worker"]["oci"]["noProcessSandbox"] is False
        assert config["worker"]["containerd"]["enabled"] is False
        assert config["cdi"]["disabled"] is True
        return
    if case == "hooks":
        spec["hooks"] = {"prestart": [{"path": "/workspace/escape"}]}
    if case == "joined-pid":
        spec["linux"]["namespaces"][0]["path"] = "/proc/1/ns/pid"
    if case == "no-pid":
        spec["linux"]["namespaces"] = [{"type": "mount"}]
    if case in {"hooks", "joined-pid", "no-pid"}:
        with pytest.raises(ValueError):
            harden_oci_spec(spec, limits)
        return
    result = (
        harden_payload_process(process, limits)
        if case == "exec"
        else harden_oci_spec(spec, limits)["process"]
    )
    assert result["noNewPrivileges"] is True
    assert all(not capabilities for capabilities in result["capabilities"].values())
    assert result["rlimits"] == limits
    assert process["noNewPrivileges"] is False


# Inspect OCI semantics, including the glibc clone3 fallback and compat ABIs.
@pytest.mark.parametrize(
    ("syscall", "argument", "expected"),
    [
        ("unshare", 0, errno.EPERM),
        ("setns", 0, errno.EPERM),
        ("mount", 0, errno.EPERM),
        ("ptrace", 0, errno.EPERM),
        ("clone", 17, 0),
        ("clone", 0x10000000 | 17, errno.EPERM),
        ("clone3", 0, errno.ENOSYS),
        ("socket", 1, 0),
        ("socket", 16, errno.EPERM),
    ],
)
def test_payload_oci_seccomp(syscall: str, argument: int, expected: int) -> None:
    profile = harden_oci_spec(
        {
            "process": {"args": ["/bin/true"]},
            "linux": {"namespaces": [{"type": "pid"}, {"type": "mount"}]},
        },
        [],
    )["linux"]["seccomp"]
    assert set(profile["architectures"]) == {"SCMP_ARCH_X86_64", "SCMP_ARCH_X86", "SCMP_ARCH_X32"}
    outcome = 0
    for rule in profile["syscalls"]:
        if syscall not in rule["names"]:
            continue
        matches = []
        for predicate in rule["args"]:
            assert predicate["index"] == 0
            value, comparison = predicate["value"], predicate["op"]
            matches.append(
                argument == value
                if comparison == "SCMP_CMP_EQ"
                else argument >= value
                if comparison == "SCMP_CMP_GE"
                else argument & value == predicate["valueTwo"]
            )
        if all(matches):
            assert rule["action"] == "SCMP_ACT_ERRNO"
            outcome = rule["errnoRet"]
    assert outcome == expected


# Real OCI files catch later exec and CLI flags bypassing the hardened bundle.
@pytest.mark.parametrize(
    "case",
    [
        "run",
        "exec",
        "global-flags",
        "inline-options",
        "version",
        "state",
        "cap-option",
        "no-pivot",
        "rootful",
        "foreign-state",
        "symlink",
        "hardlink",
        "outside",
        "writable",
        "duplicate",
        "missing-value",
    ],
)
def test_oci_guard_files(case: str, tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    bundle = state / "bundle"
    bundle.mkdir()
    process = {
        "args": ["/bin/true"],
        "capabilities": {"ambient": ["CAP_SYS_ADMIN"]},
        # A Dockerfile's own proxy settings must not route around the relay.
        "env": [
            "PATH=/usr/bin",
            "HTTPS_PROXY=http://user:pass@proxy.example.com:3128",
            "NO_PROXY=*",
        ],
    }
    spec = {
        "process": process,
        "linux": {
            "namespaces": [{"type": "pid"}, {"type": "mount"}],
            "seccomp": {"defaultAction": "SCMP_ACT_ALLOW"},
        },
    }
    target = bundle / "config.json"
    target.write_text(json.dumps(spec))
    arguments = ["run", "--bundle", str(bundle), "build-step"]
    limits = [{"type": "RLIMIT_NPROC", "soft": 128, "hard": 128}]
    profile = harden_oci_spec(spec, limits)["linux"]["seccomp"]
    egress = {"proxy": "http://127.0.0.1:40000", "ca": str(tmp_path / "ca.pem")}
    if case == "run":
        cert, key = ensure_ca(tmp_path / "ca")
        mixed = tmp_path / "mixed.pem"
        mixed.write_bytes(cert.read_bytes() + key.read_bytes())
        egress["ca"] = str(ensure_ca_bundle(cert, tmp_path / "ca", [str(mixed)]))
    policy = {"state": str(state), "limits": limits, "seccomp": profile, "egress": egress}
    if case in {"exec", "cap-option"}:
        target = state / "process.json"
        target.write_text(json.dumps(process))
        arguments = ["exec", "--process", str(target), "build-step"]
    if case == "global-flags":
        arguments = ["--log", str(state / "log"), "--log-format", "json", *arguments]
    if case == "inline-options":
        arguments = ["--rootless=true", "run", "--bundle=" + str(bundle), "build-step"]
    if case in {"version", "state"}:
        arguments = (
            ["--log", str(state / "log"), "--version"]
            if case == "version"
            else ["state", "build-step"]
        )
    if case == "cap-option":
        arguments[-1:-1] = ["--cap", "CAP_SYS_ADMIN"]
    if case == "no-pivot":
        arguments.insert(-1, "--no-pivot")
    if case == "rootful":
        arguments.insert(0, "--rootless=false")
    if case == "foreign-state":
        arguments[:0] = ["--root", str(tmp_path / "other-runtime")]
    if case == "symlink":
        real = state / "other.json"
        target.rename(real)
        target.symlink_to(real)
    if case == "hardlink":
        os.link(target, state / "other.json")
    if case == "outside":
        arguments = ["run", "--bundle", str(tmp_path), "build-step"]
        (tmp_path / "config.json").write_text(json.dumps(spec))
    if case == "writable":
        target.chmod(0o666)
    if case == "duplicate":
        arguments[-1:-1] = ["--bundle", str(bundle)]
    if case == "missing-value":
        arguments = ["run", "--bundle"]
    before = target.read_bytes()
    if case in {
        "cap-option",
        "no-pivot",
        "rootful",
        "foreign-state",
        "symlink",
        "hardlink",
        "outside",
        "writable",
        "duplicate",
        "missing-value",
    }:
        with pytest.raises((ValueError, OSError)):
            guard_arguments(arguments, policy)
        assert target.read_bytes() == before
        return
    guard_arguments(arguments, policy)
    if case in {"version", "state"}:
        assert target.read_bytes() == before
        return
    updated = json.loads(target.read_text())
    payload = updated if case == "exec" else updated["process"]
    assert payload["noNewPrivileges"] is True
    assert all(not entry for entry in payload["capabilities"].values())
    assert payload["rlimits"] == limits
    environment = dict(entry.split("=", 1) for entry in payload["env"])
    assert environment.pop("PATH") == "/usr/bin"
    assert environment == {
        **dict.fromkeys(
            ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), egress["proxy"]
        ),
        **dict.fromkeys(
            (
                "SSL_CERT_FILE",
                "REQUESTS_CA_BUNDLE",
                "CURL_CA_BUNDLE",
                "NODE_EXTRA_CA_CERTS",
                "PIP_CERT",
                "GIT_SSL_CAINFO",
            ),
            "/dev/omnigent-build-ca.pem",
        ),
    }
    if case != "exec":
        assert "SCMP_ARCH_X32" in updated["linux"]["seccomp"]["architectures"]
        assert any("unshare" in row["names"] for row in updated["linux"]["seccomp"]["syscalls"])
        assert updated["mounts"] == [
            {
                "destination": "/dev/omnigent-build-ca.pem",
                "type": "bind",
                "source": egress["ca"],
                "options": ["rbind", "ro", "nosuid", "nodev", "noexec"],
            }
        ]
        if case == "run":
            delivered = Path(updated["mounts"][0]["source"]).read_bytes()
            assert cert.read_bytes() in delivered and b"PRIVATE KEY" not in delivered


# The standalone guard must not drift from the separately reviewed tool manifest.
@pytest.mark.parametrize("case", ["wrong-bytes", "writable-mount", "symlink", "relative"])
def test_guard_runtime_pin(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = next(
        tool
        for release in PINNED_RELEASES
        for tool in release.files
        if tool.name == "buildkit-runc"
    )
    assert (runtime.size, runtime.sha256) == (_RUNC_SIZE, _RUNC_SHA256)
    impostor = tmp_path / "runtime"
    impostor.write_bytes(b"unverified executable")
    if case in {"wrong-bytes", "writable-mount"}:
        with impostor.open("r+b") as stream:
            stream.truncate(_RUNC_SIZE)
    if case == "wrong-bytes":
        monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    impostor.chmod(0o500)
    if case == "symlink":
        link = tmp_path / "link"
        link.symlink_to(impostor)
        impostor = link
    with pytest.raises((ValueError, OSError)) as error:
        _open_runtime("relative-runtime" if case == "relative" else str(impostor))
    if case == "writable-mount":
        assert "pinned read-only" in str(error.value)
    if case == "wrong-bytes":
        assert isinstance(error.value, ValueError)
        assert str(error.value) == "OCI runtime checksum mismatch"
