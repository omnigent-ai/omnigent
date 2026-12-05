"""OCI runtime admission and late installation of the sandbox's existing BPF."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAYLOAD_ROOT = "/.omnigent-runtime"
PAYLOAD_INIT = f"{PAYLOAD_ROOT}/init"
_CAPABILITIES = {
    "CAP_CHOWN",
    "CAP_DAC_OVERRIDE",
    "CAP_FOWNER",
    "CAP_FSETID",
    "CAP_KILL",
    "CAP_SETGID",
    "CAP_SETUID",
    "CAP_SETPCAP",
    "CAP_NET_BIND_SERVICE",
    "CAP_SYS_CHROOT",
    "CAP_SETFCAP",
    "CAP_AUDIT_WRITE",
}


def restrict_process(process: dict[str, Any], nonce: str | None = None) -> None:
    """Install the same filters for initial execution and subsequent exec calls."""
    arguments = process.get("args")
    if (
        not isinstance(arguments, list)
        or not arguments
        or any(not isinstance(argument, str) for argument in arguments)
    ):
        raise ValueError("OCI process requires string arguments")
    process["args"] = [PAYLOAD_INIT, *arguments]
    process["noNewPrivileges"] = True
    if nonce is not None:
        environment = process.setdefault("env", [])
        environment[:] = [
            value for value in environment if not value.startswith("OMNIGENT_DOCKER_PROFILE=")
        ]
        environment.append(f"OMNIGENT_DOCKER_PROFILE={nonce}")
    capabilities = process.get("capabilities", {})
    if not isinstance(capabilities, dict):
        raise ValueError("Invalid OCI capabilities")
    for values in capabilities.values():
        if not isinstance(values, list) or set(values) - _CAPABILITIES - {
            "CAP_NET_RAW",
            "CAP_MKNOD",
        }:
            raise ValueError("OCI capabilities exceed the sandbox profile")
        values[:] = [value for value in values if value in _CAPABILITIES]
    if process.get("apparmorProfile") == "unconfined":
        raise ValueError("Unconfined OCI process is not supported")


def restrict_spec(specification: dict[str, Any], payload: Path, nonce: str | None = None) -> None:
    """Add an immutable launcher mount without replacing the runtime's seccomp."""
    namespaces = specification.get("linux", {}).get("namespaces", [])
    # The operator's outer cgroup bounds the entire engine, including every payload.
    specification["linux"].pop("cgroupsPath", None)
    if not any(
        namespace.get("type") == "pid" and not namespace.get("path") for namespace in namespaces
    ):
        raise ValueError("Docker workloads require a private PID namespace")
    for namespace in namespaces:
        if namespace.get("type") in {"pid", "user", "mount"} and namespace.get("path"):
            raise ValueError("Joining external OCI namespaces is not supported")
    mounts = specification.setdefault("mounts", [])
    for mount in mounts:
        if mount.get("destination") == "/sys":
            mount.update(
                {
                    "type": "bind",
                    "source": str(payload / "sys"),
                    "options": ["rbind", "ro", "nosuid", "nodev", "noexec"],
                }
            )
    if any(str(mount.get("destination", "")).rstrip("/") == PAYLOAD_ROOT for mount in mounts):
        raise ValueError("The sandbox runtime mount is reserved")
    restrict_process(specification["process"], nonce)
    mounts.append(
        {
            "destination": PAYLOAD_ROOT,
            "type": "bind",
            "source": str(payload),
            "options": ["rbind", "ro", "nosuid", "nodev", "rprivate"],
        }
    )


def _option(arguments: list[str], name: str) -> str | None:
    for index, value in enumerate(arguments):
        if value == name:
            return arguments[index + 1]
        if value.startswith(name + "="):
            return value.partition("=")[2]
    return None


def _open_beneath(root: Path, source: Path) -> int:
    """Pin every component without following a workspace-controlled symlink."""
    if not root.is_absolute() or not source.is_absolute():
        raise ValueError("Docker mount paths must be absolute")
    if ".." in root.parts or ".." in source.parts:
        raise ValueError("Docker mount paths cannot contain parent traversal")
    if not source.is_relative_to(root):
        raise ValueError("Docker mount source is outside its admitted root")
    descriptor = os.open("/", os.O_PATH | os.O_NOFOLLOW)
    try:
        import stat

        for component in source.parts[1:]:
            following = os.open(component, os.O_PATH | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
            if stat.S_ISLNK(os.fstat(descriptor).st_mode):
                raise ValueError("Docker bind sources cannot be symlinks")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def pin_mounts(
    specification: dict[str, Any], settings: dict[str, Any], identifier: str, builder: bool
) -> None:
    """Resolve user mounts from broker admissions, then bind pinned filtered views."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(0x00020000) != 0:
        raise OSError(ctypes.get_errno(), "Docker mount admission namespace")
    admitted = (
        {}
        if builder
        else {
            value["destination"]: value
            for value in json.loads((Path(settings["admissions"]) / identifier).read_text())
        }
    )
    roots = [Path(value) for value in settings["roots"]]
    private = Path(settings["data"])
    for mount in specification.get("mounts", []):
        if (
            mount.get("type") != "bind"
            and "bind" not in mount.get("options", [])
            and "rbind" not in mount.get("options", [])
        ):
            continue
        expected = admitted.get(mount["destination"])
        source = Path(expected["source"] if expected else mount["source"])
        candidates = roots if expected else [private, Path("/dev"), Path("/etc")]
        if not expected and source == Path(settings["docker_init"]):
            candidates.append(source)
        root = next(
            (root for root in candidates if source == root or source.is_relative_to(root)), None
        )
        if root is None:
            raise ValueError(f"OCI mount source has no sandbox admission: {source}")
        descriptor = _open_beneath(root, source)
        try:
            target = Path(tempfile.mkdtemp(dir=private / "pins")) / "source"
            import stat

            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                target.mkdir()
            else:
                target.touch()
            pinned = f"/proc/self/fd/{descriptor}".encode()
            if libc.mount(pinned, os.fsencode(target), None, 4096 | 16384, None) != 0:
                raise OSError(ctypes.get_errno(), "Docker bind admission")
            mount["source"] = str(target)
            if expected and expected["readonly"]:
                options = mount.setdefault("options", [])
                options[:] = [option for option in options if option != "rw"]
                if "ro" not in options:
                    options.append("ro")
        finally:
            os.close(descriptor)


def main() -> None:
    """Admit an OCI operation and invoke the operator-selected real runtime."""
    configuration = Path(sys.argv[1])
    settings = json.loads(configuration.read_text())
    arguments = sys.argv[2:]
    operation = next(
        (
            value
            for value in arguments
            if value
            in {
                "create",
                "run",
                "exec",
                "start",
                "delete",
                "kill",
                "state",
                "list",
                "features",
                "spec",
                "ps",
                "update",
                "events",
                "checkpoint",
                "restore",
            }
        ),
        None,
    )
    if operation in {"checkpoint", "restore", "spec", "update"}:
        raise ValueError(f"Unsupported sandbox runtime operation: {operation}")
    if operation in {"create", "run"}:
        bundle = Path(_option(arguments, "--bundle") or _option(arguments, "-b") or os.getcwd())
        path = bundle / "config.json"
        specification = json.loads(path.read_text())
        identifier = arguments[-1]
        if (
            not identifier
            or not identifier.isascii()
            or any(not (character.isalnum() or character in "-_") for character in identifier)
        ):
            raise ValueError("Invalid sandbox runtime identifier")
        pin_mounts(specification, settings, identifier, operation == "run")
        restrict_spec(specification, Path(settings["payload"]), settings["nonce"])
        path.write_text(json.dumps(specification))
    if operation == "exec":
        path_value = _option(arguments, "--process") or _option(arguments, "-p")
        if path_value is None or "--privileged" in arguments:
            raise ValueError("Sandbox exec requires a non-privileged process specification")
        path = Path(path_value)
        process = json.loads(path.read_text())
        restrict_process(process, settings["nonce"])
        path.write_text(json.dumps(process))
    os.execv(settings["runc"], [settings["runc"], "--rootless=true", *arguments])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        message = f"Docker sandbox runtime refused execution: {error}"
        log_path = _option(sys.argv[2:], "--log")
        if log_path is not None:
            try:
                with Path(log_path).open("a") as destination:
                    destination.write(
                        json.dumps(
                            {
                                "level": "error",
                                "msg": message,
                                "time": datetime.now(UTC).isoformat(),
                            }
                        )
                        + "\n"
                    )
            except OSError:
                pass
        print(message, file=sys.stderr)
        sys.exit(126)
