"""Opt-in adversarial bind admission through the real Linux Docker runtime."""

from __future__ import annotations

import os
import shlex
import shutil
import socket
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment
from tests.inner.sandbox.conftest import run_async

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.environ.get("OMNIGENT_TEST_DOCKER") != "1",
    reason="Requires an explicitly enabled Linux Docker host with delegated cgroups",
)


def test_nested_bind_root_cannot_be_redirected_to_the_engine_socket(tmp_path: Path) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    workspace = tmp_path / "workspace"
    granted = workspace / "sub" / "engine"
    granted.mkdir(parents=True)
    executable = shutil.which("docker")
    assert executable is not None
    # A separate cwd makes admission select the nested read grant before its writable parent.
    environment = create_os_environment(
        OSEnvSpec(
            cwd=str(cwd),
            sandbox=OSEnvSandboxSpec(
                type="linux_bwrap",
                docker=True,
                allow_network=False,
                read_paths=[str(granted), str(Path(executable).parent)],
                write_paths=[str(workspace)],
            ),
        )
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    try:
        result = run_async(environment.shell("docker info --format '{{.Driver}}'", timeout=120))
        assert result.get("exit_code") == 0, result
        service = environment._helper._docker_environment
        assert service is not None and service.root is not None
        shutil.copyfile(service.root / "config/payload/init", granted / "approved-probe")
        (granted / "approved-probe").chmod(0o755)
        bind = shlex.quote(f"type=bind,source={granted},target=/engine")
        result = run_async(
            environment.shell(
                f"docker run --rm --network=none --mount {bind} "
                "omnigent-sandbox-probe /engine/approved-probe --probe"
            )
        )
        assert result.get("exit_code") == 0, result
        assert result["stdout"].strip() == "sandbox profile active"

        # Mutate through the existing sandbox without refreshing its engine or masks.
        result = run_async(
            environment.shell(
                f"mv {shlex.quote(str(workspace / 'sub'))} "
                f"{shlex.quote(str(workspace / 'original'))} && "
                f"ln -s {shlex.quote(str(service.root))} {shlex.quote(str(workspace / 'sub'))}"
            )
        )
        assert result.get("exit_code") == 0, result
        assert (workspace / "sub").is_symlink()
        assert environment._helper._docker_environment is service
        result = run_async(
            environment.shell(
                f"docker run --rm --network=none --mount {bind} "
                "omnigent-sandbox-probe /probe --probe"
            )
        )
        assert result.get("exit_code") != 0, result
        assert "Docker bind sources cannot be symlinks" in result["stderr"], result
    finally:
        environment.close()


def test_control_ancestors_cannot_move_a_reserved_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess
    from types import SimpleNamespace

    from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
    from omnigent.inner.terminal import _terminal_socket_path
    from omnigent.sandbox.docker_paths import docker_control_root
    from tests.inner.sandbox.test_docker_policy import workload_policy

    home = tmp_path / ("account-" + "a" * 80)
    home.mkdir(mode=0o700)
    monkeypatch.setattr("pwd.getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(home)))
    control = docker_control_root()
    address = _terminal_socket_path(tmp_path / "omnigent-terminal-control", reserve=True)
    assert len(os.fsencode(address.resolve())) > 107
    policy = replace(
        workload_policy(tmp_path),
        docker=False,
        bind_host_proc=False,
        cwd_allow_hidden=[".omnigent-docker"],
        deny_unix_socket_paths=[address.resolve()],
    )
    # The account parent is writable beneath this grant.
    command = """
import errno, json, os, pathlib, socket, sys
home, control, address = map(pathlib.Path, json.loads(sys.argv[1]))
for parent in (home,):
    try:
        parent.rename(parent.with_name(parent.name + '-moved'))
    except OSError as error:
        assert error.errno == errno.EBUSY, error
    else:
        raise AssertionError('A reserved control ancestor was movable')
(home / 'ordinary.txt').write_text('writable')
for path in (address, control / address.name):
    assert not path.is_socket(), path
    with socket.socket(socket.AF_UNIX) as connection:
        try:
            connection.connect(str(path))
        except OSError:
            pass
        else:
            raise AssertionError('Host control socket was reachable')
print('CONTROL_ANCESTORS_PINNED')
"""
    arguments = BwrapSandboxBackend().wrap_launcher_argv(
        [
            "/usr/bin/python3",
            "-c",
            command,
            json.dumps([str(home), str(control), str(address)]),
        ],
        policy,
        tmp_path,
    )
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(address))
        listener.listen()
        try:
            result = subprocess.run(arguments, capture_output=True, text=True, timeout=10)
        finally:
            address.unlink()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "CONTROL_ANCESTORS_PINNED" in result.stdout
    assert (home / "ordinary.txt").read_text() == "writable"
    assert home.is_dir() and control.is_dir()
