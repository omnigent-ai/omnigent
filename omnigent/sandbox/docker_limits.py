"""Discover or request delegation and bound an entire rootless engine service."""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
from pathlib import Path


def _delegation_roots(raw: str) -> dict[str, str]:
    roots = json.loads(raw)
    if (
        not isinstance(roots, dict)
        or set(roots) not in ({"unified"}, {"memory", "pids", "devices"})
        or any(
            not isinstance(value, str) or not Path(value).is_absolute() for value in roots.values()
        )
    ):
        raise ValueError("Invalid Docker cgroup delegation configuration")
    return roots


def _operator_delegation() -> dict[str, str] | None:
    for path in (
        Path(sys.prefix) / "share/omnigent/docker-cgroups.json",
        Path("/etc/omnigent/docker-cgroups.json"),
    ):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(descriptor) as source:
            identity = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(identity.st_mode)
                or identity.st_uid not in (0, os.getuid())
                or identity.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                or identity.st_size > 16384
            ):
                raise OSError(
                    "Docker cgroup manifest must be a trusted, private-write regular file"
                )
            return _delegation_roots(source.read(16385))
    return None


def _mountinfo_path(value: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def _cgroup_locations() -> dict[str, tuple[Path, Path]]:
    memberships = {}
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        _identifier, controllers, value = line.split(":", 2)
        if ".." in Path(value).parts:
            continue
        for controller in controllers.split(",") if controllers else ("unified",):
            memberships[controller] = Path(value)
    locations = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount, _, filesystem = line.partition(" - ")
        fields, details = mount.split(), filesystem.split()
        if details[0] not in {"cgroup", "cgroup2"}:
            continue
        root, point = (_mountinfo_path(value) for value in (fields[3], fields[4]))
        controllers = ("unified",) if details[0] == "cgroup2" else details[2].split(",")
        for controller in controllers:
            membership = memberships.get(controller)
            if membership is None:
                continue
            try:
                relative = membership.relative_to(root)
            except ValueError:
                if membership != Path("/"):
                    continue
                relative = Path(".")
            locations[controller] = point, point / relative
    return locations


def _discover_delegation() -> dict[str, str] | None:
    locations = _cgroup_locations()
    for controllers in (("unified",), ("memory", "pids", "devices")):
        roots = {}
        for controller in controllers:
            location = locations.get(controller)
            if location is None:
                break
            mount, current = location
            for candidate in (current, *current.parents):
                if not candidate.is_relative_to(mount):
                    break
                if not os.access(candidate, os.W_OK | os.X_OK):
                    continue
                if controller == "unified":
                    try:
                        enabled = (candidate / "cgroup.subtree_control").read_text().split()
                    except OSError:
                        continue
                    if not {"memory", "pids"}.issubset(enabled):
                        continue
                roots[controller] = str(candidate)
                break
        if set(roots) == set(controllers):
            return roots
    return None


def _systemd_delegation(name: str) -> tuple[dict[str, str], subprocess.Popen[str]]:
    executable = shutil.which("systemd-run")
    if executable is None:
        raise OSError("No usable cgroup delegation or systemd user manager is available")
    environment = {
        "PATH": os.defpath,
        "HOME": str(Path.home()),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
    }
    if address := os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        environment["DBUS_SESSION_BUS_ADDRESS"] = address
    process = subprocess.Popen(
        [
            executable,
            "--user",
            "--scope",
            "--quiet",
            "--property=Delegate=yes",
            f"--unit=omnigent-docker-{name}",
            sys.executable,
            "-I",
            str(Path(__file__).resolve()),
            "--delegate",
            str(os.getpid()),
        ],
        cwd="/",
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        if not select.select([process.stdout], [], [], 10)[0]:
            raise OSError("Timed out requesting systemd user cgroup delegation")
        roots = _delegation_roots(process.stdout.readline(16385))
        return roots, process
    except BaseException:
        _stop_delegation(process)
        raise


def _stop_delegation(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def _hold_delegation(owner: int) -> None:
    descriptor = os.pidfd_open(owner)
    try:
        location = _cgroup_locations().get("unified")
        if location is None:
            raise OSError("Automatic systemd delegation requires cgroup v2")
        _mount, parent = location
        DockerLimits._verify_filesystem(parent, True)
        available = (parent / "cgroup.controllers").read_text().split()
        if not {"memory", "pids"}.issubset(available):
            raise OSError("The systemd user scope did not delegate memory and pids")
        manager = parent / "manager"
        manager.mkdir(mode=0o700)
        (manager / "cgroup.procs").write_text(str(os.getpid()))
        (parent / "cgroup.subtree_control").write_text("+memory +pids")
        print(json.dumps({"unified": str(parent)}), flush=True)
        ready, _, _ = select.select([descriptor, sys.stdin], [], [])
        if descriptor in ready:
            return
        request = json.loads(sys.stdin.readline(65537))
        directory = Path(request["directory"]).resolve(strict=True)
        if directory.parent != parent or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", directory.name
        ):
            raise ValueError("Invalid Docker supervisor delegation")
        if (directory / "memory.max").read_text().strip() != str(3 * 1024**3) or (
            directory / "pids.max"
        ).read_text().strip() != "512":
            raise OSError("Docker supervisor requires enforced resource limits")
        # Move within our delegated scope, never across the login session's ancestor.
        (directory / "cgroup.procs").write_text(str(os.getpid()))
        print("attached", flush=True)
        os.execve(request["command"][0], request["command"], request["env"])
    finally:
        os.close(descriptor)


class DockerLimits:
    """Use a private child of delegated cgroup roots; never relax parent limits."""

    def __init__(self, name: str, delegation: str | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
            raise ValueError("Invalid Docker cgroup service name")
        self.directories: list[Path] = []
        self.mounts: list[tuple[Path, str]] = []
        self._delegation_process: subprocess.Popen[str] | None = None
        try:
            raw = delegation or os.environ.get("OMNIGENT_DOCKER_CGROUPS")
            roots = (
                _delegation_roots(raw) if raw else _operator_delegation() or _discover_delegation()
            )
            if roots is None:
                try:
                    roots, self._delegation_process = _systemd_delegation(name)
                except (OSError, ValueError) as error:
                    raise OSError(
                        "Docker requires delegated cgroups with memory and process limits. "
                        "Automatic delegation was unavailable; the host administrator must "
                        "provision Docker resource delegation for this runner."
                    ) from error
            for controller, root in roots.items():
                parent = Path(root).resolve(strict=True)
                self._verify_filesystem(parent, controller == "unified")
                marker = {
                    "unified": "cgroup.controllers",
                    "memory": "memory.limit_in_bytes",
                    "pids": "pids.max",
                    "devices": "devices.list",
                }[controller]
                if not (parent / marker).is_file():
                    raise OSError(f"Not a delegated {controller} cgroup: {parent}")
                directory = parent / name
                if directory not in self.directories:
                    directory.mkdir(mode=0o700)
                    self.directories.append(directory)
                self.mounts.append(
                    (
                        directory,
                        "/sys/fs/cgroup"
                        if controller == "unified"
                        else f"/sys/fs/cgroup/{controller}",
                    )
                )
                if controller == "unified":
                    (directory / "memory.max").write_text(str(3 * 1024**3))
                    (directory / "memory.swap.max").write_text("0")
                    (directory / "memory.oom.group").write_text("1")
                    (directory / "pids.max").write_text("512")
                elif controller == "memory":
                    (directory / "memory.limit_in_bytes").write_text(str(3 * 1024**3))
                    swap = directory / "memory.memsw.limit_in_bytes"
                    if swap.exists():
                        swap.write_text(str(3 * 1024**3))
                elif controller == "pids":
                    (directory / "pids.max").write_text("512")
        except BaseException:
            self.close()
            raise

    def attach(self, identifier: int) -> None:
        if self._delegation_process is not None:
            raise OSError("Automatic Docker delegation requires starting inside its scope")
        for directory in self.directories:
            (directory / "cgroup.procs").write_text(str(identifier))

    def start_in_scope(
        self, command: list[str], environment: dict[str, str]
    ) -> subprocess.Popen[str] | None:
        """Turn the delegated holder into the supervisor, keeping its pipes and PID."""
        process = self._delegation_process
        if process is None:
            return None
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(
            json.dumps(
                {"directory": str(self.directories[0]), "command": command, "env": environment}
            )
            + "\n"
        )
        process.stdin.flush()
        if not select.select([process.stdout], [], [], 10)[0]:
            raise OSError("Timed out starting the delegated Docker supervisor")
        if process.stdout.readline().strip() != "attached":
            raise OSError("The delegated Docker supervisor could not enter its resource limits")
        self._delegation_process = None
        return process

    def close(self) -> None:
        errors: list[OSError | subprocess.SubprocessError] = []
        if self._delegation_process is not None:
            try:
                _stop_delegation(self._delegation_process)
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(error)
            else:
                self._delegation_process = None
        for directory in reversed(self.directories[:]):
            try:
                with contextlib.suppress(FileNotFoundError):
                    directory.rmdir()
            except OSError as error:
                errors.append(error)
            else:
                self.directories.remove(directory)
        if errors:
            raise errors[0]

    @staticmethod
    def _verify_filesystem(path: Path, unified: bool) -> None:
        selected: tuple[int, str] = (0, "")
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            mount, _, filesystem = line.partition(" - ")
            fields = mount.split()
            point = _mountinfo_path(fields[4])
            if path.is_relative_to(point) and len(point.parts) >= selected[0]:
                selected = (len(point.parts), filesystem.split()[0])
        if selected[1] != ("cgroup2" if unified else "cgroup"):
            raise OSError("Docker resource limits require a real delegated cgroup filesystem")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--delegate":
        raise SystemExit(2)
    _hold_delegation(int(sys.argv[2]))
