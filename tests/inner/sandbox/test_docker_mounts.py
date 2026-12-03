"""Opt-in adversarial bind admission through the real Linux Docker runtime."""

from __future__ import annotations

import os
import shlex
import shutil
import sys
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
