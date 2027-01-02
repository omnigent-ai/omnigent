"""Dormant OCI and daemon policy; no activation caller exists yet."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from omnigent.inner._seccomp import baseline_denylist_rules
from omnigent.inner.bwrap_sandbox import _bwrap_extra_seccomp_rules
from omnigent.sandbox.build_oci_guard import harden_process, harden_spec


def payload_seccomp() -> dict[str, Any]:
    """Render the agent's two filters in OCI format for the pinned amd64 runtime."""
    comparisons = (
        "",
        "SCMP_CMP_NE",
        "SCMP_CMP_LT",
        "SCMP_CMP_LE",
        "SCMP_CMP_EQ",
        "SCMP_CMP_GE",
        "SCMP_CMP_GT",
        "SCMP_CMP_MASKED_EQ",
    )
    syscalls = []
    for rule in (*baseline_denylist_rules(), *_bwrap_extra_seccomp_rules()):
        if rule.action & 0xFFFF0000 != 0x00050000:
            raise ValueError("Unsupported agent seccomp action")
        syscalls.append(
            {
                "names": [rule.syscall],
                "action": "SCMP_ACT_ERRNO",
                "errnoRet": rule.action & 0xFFFF,
                "args": [
                    {
                        "index": arg.arg,
                        "op": comparisons[arg.op],
                        "value": arg.datum_a,
                        "valueTwo": arg.datum_b,
                    }
                    for arg in rule.arg_filters
                ],
            }
        )
    return {
        "defaultAction": "SCMP_ACT_ALLOW",
        "architectures": ["SCMP_ARCH_X86_64", "SCMP_ARCH_X86", "SCMP_ARCH_X32"],
        "syscalls": syscalls,
    }


def harden_payload_process(
    process: dict[str, Any], limits: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply trusted agent ceilings to both initial RUN and later exec processes."""
    return harden_process(process, limits)


def harden_oci_spec(spec: dict[str, Any], limits: list[dict[str, Any]]) -> dict[str, Any]:
    """Enforce payload restrictions before the trusted OCI runtime sees the bundle."""
    return harden_spec(spec, limits, payload_seccomp())


def daemon_configuration(
    state: Path, socket_path: Path, runtime_guard: Path, snapshotter: str
) -> str:
    """Return fixed runner policy, never merging workspace or Docker configuration."""
    if snapshotter not in {"native", "overlayfs"}:
        raise ValueError("Build engine requires the native or verified overlay snapshotter")
    if not all(path.is_absolute() for path in (state, socket_path, runtime_guard)):
        raise ValueError("Build engine paths must be absolute runner paths")

    def quote(value: object) -> str:
        return json.dumps(str(value))

    return f"""root = {quote(state)}
insecure-entitlements = []
[grpc]
address = [{quote("unix://" + str(socket_path))}]
[worker.oci]
enabled = true
rootless = true
noProcessSandbox = false
snapshotter = {quote(snapshotter)}
binary = {quote(runtime_guard)}
networkMode = "host"
[worker.containerd]
enabled = false
[cdi]
disabled = true
[frontend."dockerfile.v0"]
enabled = true
[frontend."gateway.v0"]
enabled = false
[otel]
socketPath = {quote(state / "otel-grpc.sock")}
"""
