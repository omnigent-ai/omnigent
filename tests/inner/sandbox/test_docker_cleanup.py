"""Cleanup faults must preserve ownership until every workload is gone."""

from __future__ import annotations

import errno
import signal
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.inner.datamodel import CredentialProxySpec, GitSshBinding, TcpEgressRoute
from omnigent.inner.os_env import _HelperProcessClient
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox import docker, docker_limits


@pytest.fixture
def policy(monkeypatch):
    monkeypatch.setattr(docker.sys, "platform", "linux")
    return SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[],
        write_roots=[],
        write_files=[],
        allow_network=False,
        docker=True,
    )


@pytest.fixture
def environment(tmp_path, policy):
    owner = docker.DockerEnvironment(policy, tmp_path)
    owner.root = tmp_path / "service"
    owner.root.mkdir()
    owner.process = Mock(pid=12345, poll=Mock(return_value=None), wait=Mock(return_value=0))
    owner.reaper = Mock(wait=Mock(return_value=0))
    owner.limits = Mock(spec=docker_limits.DockerLimits)
    return owner


def test_broken_stdin_does_not_abandon_the_supervisor(environment):
    process, reaper, limits, root = (
        environment.process,
        environment.reaper,
        environment.limits,
        environment.root,
    )
    process.stdin.close.side_effect = BrokenPipeError("Supervisor closed its input")

    environment.close()
    environment.close()

    process.terminate.assert_called_once()
    process.wait.assert_called_once_with(timeout=15)
    process.stdout.close.assert_called_once()
    process.stderr.close.assert_called_once()
    reaper.wait.assert_called_once_with(timeout=15)
    limits.close.assert_called_once()
    assert environment.process is environment.reaper is environment.limits is None
    assert environment.root is None and not root.exists()


@pytest.mark.parametrize("fault", ["supervisor", "reaper", "limits"])
def test_failed_cleanup_releases_independent_resources_and_can_retry(
    environment, monkeypatch, fault
):
    process, reaper, limits, root = (
        environment.process,
        environment.reaper,
        environment.limits,
        environment.root,
    )
    kill_group = Mock()
    monkeypatch.setattr(docker.os, "killpg", kill_group)
    if fault == "supervisor":
        process.wait.side_effect = [
            subprocess.TimeoutExpired("supervisor", 15),
            subprocess.TimeoutExpired("supervisor", 5),
            0,
        ]
        expected = subprocess.TimeoutExpired
    elif fault == "reaper":
        reaper.wait.side_effect = [subprocess.TimeoutExpired("reaper", 15), 0]
        expected = subprocess.TimeoutExpired
    else:
        reaper.wait.return_value = 1
        limits.close.side_effect = [OSError(errno.EBUSY, "Workload still owns the cgroup"), None]
        expected = OSError

    with pytest.raises(expected):
        environment.close()

    # Even a failed reap must not discard the state needed to finish teardown.
    assert environment.root == root and root.exists()
    assert environment.process is (process if fault == "supervisor" else None)
    assert environment.reaper is (reaper if fault == "reaper" else None)
    assert environment.limits is (limits if fault == "limits" else None)
    reaper.wait.assert_called_once_with(timeout=15)
    limits.close.assert_called_once()
    process.stderr.close.assert_called_once()
    if fault == "supervisor":
        kill_group.assert_called_once_with(process.pid, signal.SIGKILL)
    else:
        kill_group.assert_not_called()

    environment.close()
    assert environment.process is environment.reaper is environment.limits is None
    assert environment.root is None and not root.exists()


def test_prepare_cannot_overwrite_an_unfinished_teardown(environment, monkeypatch):
    reaper, root = environment.reaper, environment.root
    reaper.wait.side_effect = subprocess.TimeoutExpired("reaper", 15)
    start = Mock()
    monkeypatch.setattr(environment, "_start", start)

    with pytest.raises(subprocess.TimeoutExpired):
        environment.close()
    with pytest.raises(subprocess.TimeoutExpired):
        environment.prepare()

    start.assert_not_called()
    assert environment.reaper is reaper
    assert environment.root == root and root.exists()


def test_helper_restart_retries_retained_docker_cleanup_before_replacement(
    environment, monkeypatch
):
    limits, root = environment.limits, environment.root
    cleanup_error = OSError(errno.EBUSY, "Workload still owns the cgroup")
    limits.close.side_effect = [cleanup_error, cleanup_error, None]
    replacement = Mock(spec=docker.DockerEnvironment)
    replacement.prepare.return_value = (environment.launch_policy, {})
    factory = Mock(return_value=replacement)
    monkeypatch.setattr(docker, "DockerEnvironment", factory)
    helper = _HelperProcessClient(
        cwd=environment.cwd,
        shell_path="/bin/sh",
        sandbox=environment.launch_policy,
    )
    helper._docker_environment = environment
    helper._proc = Mock(poll=Mock(return_value=1))
    private_dir = environment.cwd / "helper"
    private_dir.mkdir()
    (private_dir / "config").touch()
    helper._tmpdir = private_dir
    git_ssh, tcp_egress, containment = Mock(), Mock(), Mock()
    helper._git_ssh_broker = git_ssh
    helper._tcp_egress_broker = tcp_egress
    helper._sandbox_handle = containment
    process = Mock(poll=Mock(return_value=None))
    process.stdout.readline.return_value = '{"content": "ready"}\n'

    def start_helper():
        helper._prepared = helper._prepare_locked()
        helper._proc = process

    monkeypatch.setattr(helper, "_start_unchecked_locked", start_helper)
    try:
        # A failed stop clears the helper process before Docker teardown finishes.
        for _attempt in range(2):
            with pytest.raises(OSError, match="Workload still owns the cgroup"):
                helper.request({"op": "read", "path": "example.txt"})

            assert helper._proc is None
            assert helper._docker_environment is environment
            assert environment.root == root and root.exists()
            assert helper._tmpdir is None and not private_dir.exists()
            assert helper._git_ssh_broker is helper._tcp_egress_broker is None
            containment.close.assert_called_once_with()
            git_ssh.stop.assert_called_once_with()
            tcp_egress.stop.assert_called_once_with()
            factory.assert_not_called()

        assert helper.request({"op": "read", "path": "example.txt"}) == {"content": "ready"}
        assert limits.close.call_count == 3
        assert environment.root is None and not root.exists()
        assert helper._docker_environment is replacement
        factory.assert_called_once_with(environment.launch_policy, environment.cwd)
        replacement.prepare.assert_called_once_with()
    finally:
        limits.close.side_effect = None
        helper.close()


def test_failed_state_removal_can_retry(environment, monkeypatch):
    root = environment.root
    remove = Mock(side_effect=PermissionError("State removal temporarily unavailable"))
    with monkeypatch.context() as cleanup_patch:
        cleanup_patch.setattr(docker.shutil, "rmtree", remove)

        with pytest.raises(PermissionError):
            environment.close()
        assert environment.root == root and root.exists()

    environment.close()
    assert environment.root is None and not root.exists()


@pytest.mark.parametrize("fault", ["directory", "delegation"])
def test_limits_cleanup_preserves_failed_resources_and_attempts_other_releases(
    tmp_path, monkeypatch, fault
):
    owner = docker_limits.DockerLimits.__new__(docker_limits.DockerLimits)
    available, busy = tmp_path / "available", tmp_path / "busy"
    available.mkdir()
    busy.mkdir()
    owner.directories = [available, busy]
    process = Mock()
    owner._delegation_process = process
    original_remove = Path.rmdir

    def remove(path):
        if fault == "directory" and path == busy:
            raise OSError(errno.EBUSY, "Workload is still alive")
        original_remove(path)

    monkeypatch.setattr(Path, "rmdir", remove)
    stop = Mock(
        side_effect=subprocess.TimeoutExpired("scope", 5) if fault == "delegation" else None
    )
    monkeypatch.setattr(docker_limits, "_stop_delegation", stop)

    with pytest.raises((OSError, subprocess.TimeoutExpired)):
        owner.close()

    assert not available.exists()
    assert busy.exists() is (fault == "directory")
    assert owner.directories == ([busy] if fault == "directory" else [])
    stop.assert_called_once_with(process)
    assert owner._delegation_process is (process if fault == "delegation" else None)

    monkeypatch.setattr(Path, "rmdir", original_remove)
    stop.side_effect = None
    owner.close()
    assert owner.directories == [] and not busy.exists()
    assert owner._delegation_process is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("copy_on_write_roots", [Path("/workspace")]),
        ("credential_proxy", CredentialProxySpec(entries=[])),
        (
            "git_ssh",
            [
                GitSshBinding(
                    host="git.example.test",
                    port=22,
                    username="git",
                    repository="team/project",
                    operations=frozenset({"read"}),
                    identity_file="/credentials/key",
                    known_hosts_file="/credentials/known_hosts",
                )
            ],
        ),
        ("tcp_egress", [TcpEgressRoute(name="service", host="service.example.test", port=443)]),
        ("egress_socket_path", "/tmp/egress.sock"),
    ],
    ids=["copy-on-write", "credential-proxy", "git-ssh", "tcp-egress", "egress-socket"],
)
def test_unsupported_policy_is_rejected_before_startup(
    tmp_path, monkeypatch, policy, field, value
):
    start = Mock()
    monkeypatch.setattr(docker.DockerEnvironment, "_start", start)

    with pytest.raises(ValueError, match="does not yet support"):
        docker.DockerEnvironment(replace(policy, **{field: value}), tmp_path).prepare()

    start.assert_not_called()
