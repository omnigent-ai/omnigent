"""Standalone trusted OCI guard. The bootstrap supplies its protected policy file."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

# Kept literal because the copied guard imports only the standard library.
_RUNC_SIZE = 14207336
_RUNC_SHA256 = "bffb2e04341a44eb99167b764881007ff0dd7eb976c502feeaa2b98f56fe21b0"
# Under the container's /dev tmpfs, so the mount point never lands in a layer.
_CA_TARGET = "/dev/omnigent-build-ca.pem"
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_CA_NAMES = (
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "PIP_CERT",
    "GIT_SSL_CAINFO",
)
_BYPASS_NAMES = ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy")


def _egress_environment(environment: object, proxy: str) -> list[str]:
    """Point every build process at the tokenless relay and the read-only CA."""
    if not isinstance(environment, list) or any(
        not isinstance(entry, str) for entry in environment
    ):
        raise ValueError("Build payload environment must be a list of strings")
    replaced = {*_PROXY_NAMES, *_CA_NAMES, *_BYPASS_NAMES}
    return [
        *(entry for entry in environment if entry.partition("=")[0] not in replaced),
        *(f"{name}={proxy}" for name in _PROXY_NAMES),
        *(f"{name}={_CA_TARGET}" for name in _CA_NAMES),
    ]


def harden_process(
    process: dict[str, Any],
    limits: list[dict[str, Any]],
    egress: dict[str, str] | None = None,
) -> dict[str, Any]:
    result = copy.deepcopy(process)
    result["noNewPrivileges"] = True
    result["capabilities"] = {
        name: [] for name in ("bounding", "effective", "inheritable", "permitted", "ambient")
    }
    result["rlimits"] = copy.deepcopy(limits)
    if egress is not None:
        result["env"] = _egress_environment(result.get("env", []), egress["proxy"])
    return result


def harden_spec(
    spec: dict[str, Any],
    limits: list[dict[str, Any]],
    seccomp: dict[str, Any],
    egress: dict[str, str] | None = None,
) -> dict[str, Any]:
    result = copy.deepcopy(spec)
    if result.get("hooks"):
        raise ValueError("Build payloads cannot install runtime hooks")
    linux, process = result.get("linux"), result.get("process")
    if not isinstance(linux, dict) or not isinstance(process, dict):
        raise ValueError("Build payload requires a Linux OCI process")
    namespaces = linux.get("namespaces", [])
    if not isinstance(namespaces, list) or any(
        not isinstance(ns, dict) or ns.get("path") for ns in namespaces
    ):
        raise ValueError("Build payload cannot join an arbitrary namespace")
    if not {"pid", "mount"} <= {ns.get("type") for ns in namespaces}:
        raise ValueError("Build payload requires private process and mount namespaces")
    result["process"] = harden_process(process, limits, egress)
    linux["seccomp"] = copy.deepcopy(seccomp)
    if egress is not None:
        mounts = result.setdefault("mounts", [])
        if not isinstance(mounts, list):
            raise ValueError("Build payload mounts must be a list")
        mounts.append(
            {
                "destination": _CA_TARGET,
                "type": "bind",
                "source": egress["ca"],
                "options": ["rbind", "ro", "nosuid", "nodev", "noexec"],
            }
        )
    return result


def _read_owned(path: Path) -> Any:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o022
        ):
            raise ValueError("OCI guard input is not a private builder file")
        return json.load(stream)


def _options(
    arguments: list[str], valued: set[str], switches: set[str]
) -> tuple[int, dict[str, str]]:
    index, found = 0, {}
    while index < len(arguments) and arguments[index].startswith("--"):
        name, separator, value = arguments[index].partition("=")
        if name in found:
            raise ValueError("Repeated OCI runtime option")
        if name in switches and not separator:
            found[name] = "true"
        elif name in valued:
            if not separator:
                index += 1
                if index == len(arguments):
                    raise ValueError("Missing OCI runtime option value")
                value = arguments[index]
            found[name] = value
        else:
            raise ValueError("Unsupported OCI runtime option")
        index += 1
    return index, found


def guard_arguments(arguments: list[str], policy: dict[str, Any]) -> None:
    """Rewrite only the bundle/process file selected by the pinned BuildKit client."""
    command_index, global_options = _options(
        arguments, {"--root", "--log", "--log-format", "--rootless"}, {"--debug", "--version"}
    )
    if global_options.get("--rootless", "true") != "true":
        raise ValueError("Rootful runtime fallback is forbidden")
    if (
        "--root" in global_options
        and Path(global_options["--root"]) != Path(policy["state"]) / "runc"
    ):
        raise ValueError("OCI runtime state must be private to this builder")
    if "--version" in global_options:
        if command_index != len(arguments):
            raise ValueError("Unexpected arguments after OCI runtime version request")
        return
    if command_index >= len(arguments):
        raise ValueError("Missing OCI runtime command")
    command = arguments[command_index]
    if command not in {"run", "exec", "state", "delete", "kill", "ps", "list", "features"}:
        raise ValueError("Unsupported OCI runtime command")
    if command not in {"run", "exec"}:
        return
    option = "--bundle" if command == "run" else "--process"
    tail = arguments[command_index + 1 :]
    count, options = _options(
        tail,
        {option, "--pid-file", "--console-socket", "--pidfd-socket"},
        {"--keep", "--detach"} if command == "run" else {"--detach"},
    )
    if option not in options or len(tail[count:]) != 1:
        raise ValueError("OCI runtime requires an explicit bundle or process file")
    target = Path(options[option])
    if command == "run":
        target /= "config.json"
    if target.is_symlink():
        raise ValueError("OCI input cannot be a symlink")
    target = target.resolve(strict=True)
    if not target.is_relative_to(Path(policy["state"]).resolve(strict=True)):
        raise ValueError("OCI input is outside private builder state")
    original = _read_owned(target)
    updated = (
        harden_spec(original, policy["limits"], policy["seccomp"], policy["egress"])
        if command == "run"
        else harden_process(original, policy["limits"], policy["egress"])
    )
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".guard-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(updated, stream)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _open_runtime(path: str) -> int:
    if not Path(path).is_absolute():
        raise ValueError("OCI runtime requires an absolute pinned binary path")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o500
            or info.st_size != _RUNC_SIZE
            or not os.fstatvfs(descriptor).f_flag & os.ST_RDONLY
        ):
            raise ValueError("OCI runtime requires the pinned read-only cache file")
        digest = hashlib.sha256()
        remaining = _RUNC_SIZE + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            digest.update(chunk)
        if remaining != 1 or digest.hexdigest() != _RUNC_SHA256:
            raise ValueError("OCI runtime checksum mismatch")
        os.lseek(descriptor, 0, os.SEEK_SET)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def main() -> None:
    policy = _read_owned(Path(__file__).with_name("policy.json"))
    # UID/network admission happens before daemon startup in the trusted bootstrap.
    guard_arguments(sys.argv[1:], policy)
    binary = policy["runc"]
    descriptor = _open_runtime(binary)
    state = policy["state"]
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": state,
        "TMPDIR": state,
        "XDG_RUNTIME_DIR": state,
    }
    try:
        os.execve(
            descriptor,
            [binary, "--rootless=true", "--root", str(Path(state) / "runc"), *sys.argv[1:]],
            environment,
        )
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    main()
