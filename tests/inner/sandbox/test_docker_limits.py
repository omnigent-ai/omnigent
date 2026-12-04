"""Automatic resource delegation never substitutes unbounded Docker execution."""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.sandbox import docker_limits as limits

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux cgroup delegation")


def test_cgroup_mounts_resolve_controller_memberships_and_namespaced_roots(monkeypatch):
    original = Path.read_text
    contents = {
        "/proc/self/cgroup": "0::/tenant/runner\n5:memory,pids:/tenant/runner\n6:devices:/\n",
        "/proc/self/mountinfo": (
            "1 0 0:1 /tenant /sys/fs/cgroup/unified rw - cgroup2 cgroup rw\n"
            "2 0 0:2 /tenant /sys/fs/cgroup/combined rw - cgroup cgroup rw,memory,pids\n"
            "3 0 0:3 /host /sys/fs/cgroup/devices rw - cgroup cgroup rw,devices\n"
        ),
    }
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path, *args, **kwargs: (
            contents.get(str(path)) if str(path) in contents else original(path, *args, **kwargs)
        ),
    )
    actual = limits._cgroup_locations()
    assert actual["unified"] == (
        Path("/sys/fs/cgroup/unified"),
        Path("/sys/fs/cgroup/unified/runner"),
    )
    assert (
        actual["memory"]
        == actual["pids"]
        == (Path("/sys/fs/cgroup/combined"), Path("/sys/fs/cgroup/combined/runner"))
    )
    assert actual["devices"] == (Path("/sys/fs/cgroup/devices"), Path("/sys/fs/cgroup/devices"))


@pytest.mark.parametrize(
    "filesystems,accepted",
    [("cgroup2 tmpfs", False), ("tmpfs cgroup2", True)],
)
def test_filesystem_verification_uses_the_visible_mount_at_the_same_path(
    monkeypatch, filesystems, accepted
):
    point = "/sys/fs/cgroup"
    records = "".join(
        f"{identifier} 0 0:{identifier} / {point} rw - {filesystem} source rw\n"
        for identifier, filesystem in enumerate(filesystems.split(), 1)
    )
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: records)
    if accepted:
        limits.DockerLimits._verify_filesystem(Path(point) / "service", True)
    else:
        with pytest.raises(OSError, match="real delegated cgroup"):
            limits.DockerLimits._verify_filesystem(Path(point) / "service", True)


def test_discovery_and_verification_decode_the_same_mountinfo_escapes(monkeypatch):
    escaped = r"/sys/fs/cgroup/space\040tab\011newline\012slash\134"
    point = Path("/sys/fs/cgroup/space tab\tnewline\nslash\\")
    contents = {
        "/proc/self/cgroup": "0::/runner\n",
        "/proc/self/mountinfo": f"1 0 0:1 / {escaped} rw - cgroup2 source rw\n",
    }
    monkeypatch.setattr(Path, "read_text", lambda path, *_args, **_kwargs: contents[str(path)])

    assert limits._cgroup_locations()["unified"] == (point, point / "runner")
    limits.DockerLimits._verify_filesystem(point / "runner", True)


@pytest.mark.parametrize("enabled,expected", [("memory pids", True), ("memory", False)])
def test_discovery_uses_only_writable_delegations_with_enabled_controllers(
    tmp_path, monkeypatch, enabled, expected
):
    parent = tmp_path / "delegated"
    parent.mkdir()
    (parent / "cgroup.subtree_control").write_text(enabled)
    monkeypatch.setattr(
        limits, "_cgroup_locations", lambda: {"unified": (parent, parent / "runner")}
    )
    monkeypatch.setattr(limits.os, "access", lambda path, _mode: path == parent)
    assert limits._discover_delegation() == ({"unified": str(parent)} if expected else None)


@pytest.mark.parametrize("controllers", [("memory", "pids", "devices"), ("memory", "pids")])
def test_v1_discovery_requires_all_three_controllers(tmp_path, monkeypatch, controllers):
    roots = {controller: str(tmp_path / controller) for controller in controllers}
    monkeypatch.setattr(
        limits,
        "_cgroup_locations",
        lambda: {key: (Path(value), Path(value)) for key, value in roots.items()},
    )
    monkeypatch.setattr(limits.os, "access", lambda *_args: True)
    assert limits._discover_delegation() == (roots if len(controllers) == 3 else None)


@pytest.mark.parametrize("unsafe", [None, "symlink", "writable", "oversized", "fifo"])
def test_operator_manifest_is_discovered_and_rejects_unsafe_files(tmp_path, monkeypatch, unsafe):
    monkeypatch.setattr(limits.sys, "prefix", str(tmp_path))
    path = tmp_path / "share/omnigent/docker-cgroups.json"
    path.parent.mkdir(parents=True)
    expected = {"unified": "/sys/fs/cgroup/runner-docker"}
    if unsafe == "symlink":
        target = tmp_path / "target.json"
        target.write_text(json.dumps(expected))
        path.symlink_to(target)
    elif unsafe == "fifo":
        os.mkfifo(path)
    else:
        path.write_text("x" * 16385 if unsafe == "oversized" else json.dumps(expected))
        path.chmod(0o666 if unsafe == "writable" else 0o600)
    if unsafe:
        with pytest.raises(OSError):
            limits._operator_delegation()
    else:
        assert limits._operator_delegation() == expected


@pytest.mark.parametrize(
    "value", ["{}", '{"unified":"relative"}', '{"unified":false}', '{"memory":"/cgroup"}']
)
def test_invalid_delegation_does_not_reach_filesystem_or_service_manager(value):
    with pytest.raises(ValueError, match="Invalid Docker cgroup"):
        limits._delegation_roots(value)


@pytest.fixture
def fake_controller(tmp_path, monkeypatch):
    parent = tmp_path / "delegated"
    parent.mkdir()
    (parent / "cgroup.controllers").write_text("memory pids")
    monkeypatch.delenv("OMNIGENT_DOCKER_CGROUPS", raising=False)
    monkeypatch.setattr(limits.DockerLimits, "_verify_filesystem", lambda *_args: None)
    original = Path.rmdir

    def remove(path):
        # Kernel control files do not prevent rmdir; these ordinary fixture files do.
        if path.parent == parent:
            for child in path.iterdir():
                child.unlink()
        original(path)

    monkeypatch.setattr(Path, "rmdir", remove)
    return {"unified": str(parent)}


@pytest.mark.parametrize("source", ["explicit", "environment", "manifest", "current", "systemd"])
def test_delegation_precedence_preserves_caps_attachment_and_cleanup(
    fake_controller, monkeypatch, source
):
    manifest = Mock(return_value=fake_controller if source == "manifest" else None)
    discover = Mock(return_value=fake_controller if source == "current" else None)
    process = Mock(stdout=io.StringIO(), poll=Mock(return_value=None))
    systemd = Mock(return_value=(fake_controller, process))
    monkeypatch.setattr(limits, "_operator_delegation", manifest)
    monkeypatch.setattr(limits, "_discover_delegation", discover)
    monkeypatch.setattr(limits, "_systemd_delegation", systemd)
    if source == "environment":
        monkeypatch.setenv("OMNIGENT_DOCKER_CGROUPS", json.dumps(fake_controller))
    owner = limits.DockerLimits(
        "service-example", json.dumps(fake_controller) if source == "explicit" else None
    )
    directory = owner.directories[0]
    assert (directory / "memory.max").read_text() == str(3 * 1024**3)
    assert (directory / "memory.swap.max").read_text() == "0"
    assert (directory / "memory.oom.group").read_text() == "1"
    assert (directory / "pids.max").read_text() == "512"
    if source == "systemd":
        with pytest.raises(OSError, match="starting inside its scope"):
            owner.attach(12345)
        assert not (directory / "cgroup.procs").exists()
    else:
        owner.attach(12345)
        assert (directory / "cgroup.procs").read_text() == "12345"
    owner.close()
    assert not directory.exists()
    assert manifest.call_count == (source not in {"explicit", "environment"})
    assert discover.call_count == (source in {"current", "systemd"})
    assert systemd.call_count == (source == "systemd")
    assert process.terminate.call_count == (source == "systemd")


@pytest.mark.parametrize("control", ["memory.max", "memory.swap.max"])
def test_failed_cap_setup_releases_the_automatic_scope(fake_controller, monkeypatch, control):
    process = Mock(stdout=io.StringIO(), poll=Mock(return_value=None))
    monkeypatch.setattr(limits, "_operator_delegation", lambda: None)
    monkeypatch.setattr(limits, "_discover_delegation", lambda: None)
    monkeypatch.setattr(limits, "_systemd_delegation", lambda _name: (fake_controller, process))
    original = Path.write_text

    def refuse(path, value, *args, **kwargs):
        if path.name == control:
            raise PermissionError("Controller is not delegated")
        return original(path, value, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse)
    with pytest.raises(PermissionError):
        limits.DockerLimits("service-example")
    assert not (Path(fake_controller["unified"]) / "service-example").exists()
    process.terminate.assert_called_once()


def test_combined_v1_controllers_share_a_leaf_and_keep_both_caps(tmp_path, monkeypatch):
    parent = tmp_path / "combined"
    parent.mkdir()
    for marker in ("memory.limit_in_bytes", "pids.max", "devices.list"):
        (parent / marker).touch()
    monkeypatch.setattr(limits.DockerLimits, "_verify_filesystem", lambda *_args: None)
    roots = dict.fromkeys(("memory", "pids", "devices"), str(parent))
    owner = limits.DockerLimits("service-example", json.dumps(roots))
    directory = parent / "service-example"
    assert owner.directories == [directory]
    assert len(owner.mounts) == 3
    assert (directory / "memory.limit_in_bytes").read_text() == str(3 * 1024**3)
    assert (directory / "pids.max").read_text() == "512"
    owner.attach(12345)
    assert (directory / "cgroup.procs").read_text() == "12345"
    for control in directory.iterdir():
        control.unlink()
    owner.close()
    assert not directory.exists()


@pytest.mark.parametrize("response", ["ready", "invalid", "timeout"])
def test_systemd_requests_a_private_user_scope_and_cleans_failed_startup(monkeypatch, response):
    roots = {"unified": "/sys/fs/cgroup/user.scope"}
    process = Mock(
        stdout=io.StringIO(json.dumps(roots) + "\n" if response == "ready" else ""),
        poll=Mock(return_value=None),
    )
    start = Mock(return_value=process)
    monkeypatch.setattr(limits.shutil, "which", lambda _name: "/usr/bin/systemd-run")
    monkeypatch.setattr(limits.subprocess, "Popen", start)
    monkeypatch.setattr(
        limits.select,
        "select",
        lambda *_args: ([], [], []) if response == "timeout" else ([process.stdout], [], []),
    )
    if response == "ready":
        assert limits._systemd_delegation("service-example") == (roots, process)
        assert "--user" in start.call_args.args[0]
        assert "--property=Delegate=yes" in start.call_args.args[0]
        assert start.call_args.kwargs["cwd"] == "/"
        limits._stop_delegation(process)
    else:
        with pytest.raises((OSError, ValueError)):
            limits._systemd_delegation("service-example")
    process.terminate.assert_called_once()
    assert process.stdout.closed


@pytest.mark.parametrize("controllers", ["memory pids", "pids"])
def test_scope_holder_enables_controllers_after_moving_only_itself(
    tmp_path, monkeypatch, capsys, controllers
):
    (tmp_path / "cgroup.controllers").write_text(controllers)
    monkeypatch.setattr(limits, "_cgroup_locations", lambda: {"unified": (tmp_path, tmp_path)})
    monkeypatch.setattr(limits.DockerLimits, "_verify_filesystem", lambda *_args: None)
    descriptor = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(limits.os, "pidfd_open", lambda _owner: descriptor, raising=False)
    wait = Mock(return_value=([descriptor], [], []))
    monkeypatch.setattr(limits.select, "select", wait)
    if controllers == "pids":
        with pytest.raises(OSError, match="memory and pids"):
            limits._hold_delegation(12345)
        assert not (tmp_path / "manager").exists()
        wait.assert_not_called()
    else:
        writes = []
        original = Path.write_text

        def record(path, value, *args, **kwargs):
            writes.append(path)
            return original(path, value, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", record)
        limits._hold_delegation(12345)
        assert json.loads(capsys.readouterr().out) == {"unified": str(tmp_path)}
        assert (tmp_path / "manager/cgroup.procs").read_text() == str(os.getpid())
        assert (tmp_path / "cgroup.subtree_control").read_text() == "+memory +pids"
        # Domain controllers require an empty parent before they can be enabled.
        assert writes == [tmp_path / "manager/cgroup.procs", tmp_path / "cgroup.subtree_control"]
        wait.assert_called_once_with([descriptor, limits.sys.stdin], [], [])
    with pytest.raises(OSError):
        os.fstat(descriptor)


@pytest.mark.parametrize("response", ["attached", "refused", "timeout"])
def test_scope_supervisor_reuses_the_scoped_pid_instead_of_migrating_from_login(
    tmp_path, monkeypatch, response
):
    owner = limits.DockerLimits.__new__(limits.DockerLimits)
    owner.directories = [tmp_path / "service-example"]
    process = Mock(stdin=io.StringIO(), stdout=io.StringIO(response + "\n"), stderr=io.StringIO())
    owner._delegation_process = process
    monkeypatch.setattr(
        limits.select,
        "select",
        lambda *_args: ([], [], []) if response == "timeout" else ([process.stdout], [], []),
    )
    command = ["/usr/bin/python3", "-I", "supervisor.py"]
    environment = {"PATH": "/usr/bin"}
    if response == "attached":
        assert owner.start_in_scope(command, environment) is process
        assert owner._delegation_process is None
        assert owner.start_in_scope(command, environment) is None
    else:
        with pytest.raises(OSError):
            owner.start_in_scope(command, environment)
        assert owner._delegation_process is process
    assert json.loads(process.stdin.getvalue()) == {
        "directory": str(owner.directories[0]),
        "command": command,
        "env": environment,
    }


@pytest.mark.parametrize("valid", [True, False])
def test_scope_executes_supervisor_only_after_entering_its_bounded_child(
    tmp_path, monkeypatch, capsys, valid
):
    (tmp_path / "cgroup.controllers").write_text("memory pids")
    service = tmp_path / "service-example"
    service.mkdir()
    (service / "memory.max").write_text(str(3 * 1024**3) if valid else "max")
    (service / "pids.max").write_text("512")
    command = ["/usr/bin/python3", "-I", "supervisor.py"]
    environment = {"PATH": "/usr/bin"}
    incoming = io.StringIO(
        json.dumps({"directory": str(service), "command": command, "env": environment}) + "\n"
    )
    descriptor = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(limits.os, "pidfd_open", lambda _owner: descriptor)
    monkeypatch.setattr(limits, "_cgroup_locations", lambda: {"unified": (tmp_path, tmp_path)})
    monkeypatch.setattr(limits.DockerLimits, "_verify_filesystem", lambda *_args: None)
    monkeypatch.setattr(limits.sys, "stdin", incoming)
    monkeypatch.setattr(limits.select, "select", lambda *_args: ([incoming], [], []))
    execute = Mock(side_effect=RuntimeError("exec replaces this process"))
    monkeypatch.setattr(limits.os, "execve", execute)
    if valid:
        with pytest.raises(RuntimeError, match="exec replaces"):
            limits._hold_delegation(12345)
        execute.assert_called_once_with(command[0], command, environment)
        assert (service / "cgroup.procs").read_text() == str(os.getpid())
        assert capsys.readouterr().out.endswith("attached\n")
    else:
        with pytest.raises(OSError, match="enforced resource limits"):
            limits._hold_delegation(12345)
        execute.assert_not_called()
        assert not (service / "cgroup.procs").exists()
    with pytest.raises(OSError):
        os.fstat(descriptor)
