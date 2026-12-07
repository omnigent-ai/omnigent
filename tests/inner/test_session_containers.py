"""A session's ``docker`` wrapper labels what it starts; ending the session prunes them.

Both use a fake ``docker`` script that records its arguments, so no container is
created or removed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.inner.session_containers import (
    WRAPPER_DIR_NAME,
    prepare_session_docker_env,
    remove_stopped_session_containers,
)

_LABEL = "omnigent.session_id=conv_a"


def _fake_docker(directory: Path, script: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    docker = directory / "docker"
    docker.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    docker.chmod(0o755)
    return docker


def _recording_docker(tmp_path: Path) -> tuple[Path, Path]:
    calls = tmp_path / "args.txt"
    _fake_docker(tmp_path / "real-bin", f"printf '%s\\n' \"$@\" > {calls}")
    return tmp_path / "real-bin", calls


def _run_docker(env: dict[str, str], *args: str) -> None:
    docker = shutil.which("docker", path=env["PATH"])
    assert docker is not None
    subprocess.run([docker, *args], env=env, check=True)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["run", "--rm", "alpine", "true"], ["run", "--label", _LABEL, "--rm", "alpine", "true"]),
        (["create", "alpine"], ["create", "--label", _LABEL, "alpine"]),
        (["container", "run", "alpine"], ["container", "run", "--label", _LABEL, "alpine"]),
        (["container", "create", "alpine"], ["container", "create", "--label", _LABEL, "alpine"]),
        (["ps", "-a"], ["ps", "-a"]),
        (["container", "ls"], ["container", "ls"]),
    ],
)
def test_the_wrapper_labels_only_what_the_session_starts(
    tmp_path: Path, args: list[str], expected: list[str]
) -> None:
    real_bin, calls = _recording_docker(tmp_path)
    env = {"PATH": f"{real_bin}{os.pathsep}/usr/bin{os.pathsep}/bin"}

    assert prepare_session_docker_env(env, tmp_path / "private", "conv_a")

    assert env["PATH"].split(os.pathsep)[0] == str(tmp_path / "private" / WRAPPER_DIR_NAME)
    _run_docker(env, *args)
    assert calls.read_text(encoding="utf-8").splitlines() == expected


def test_a_session_inside_another_labels_with_its_own_id_only(tmp_path: Path) -> None:
    real_bin, calls = _recording_docker(tmp_path)
    env = {"PATH": f"{real_bin}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    assert prepare_session_docker_env(env, tmp_path / "outer", "conv_outer")
    assert prepare_session_docker_env(env, tmp_path / "inner", "conv_inner")

    _run_docker(env, "run", "alpine")

    assert calls.read_text(encoding="utf-8").splitlines() == [
        "run",
        "--label",
        "omnigent.session_id=conv_inner",
        "alpine",
    ]


@pytest.mark.parametrize(
    ("docker_on_path", "session_id"), [(False, "conv_a"), (True, "conv a; rm -rf /")]
)
def test_no_wrapper_without_a_docker_cli_or_with_an_unsafe_id(
    tmp_path: Path, docker_on_path: bool, session_id: str
) -> None:
    real_bin, _calls = _recording_docker(tmp_path)
    # Without docker on PATH, `command -v docker` must keep failing in the session.
    path = str(real_bin) if docker_on_path else str(tmp_path / "empty")
    env = {"PATH": path}

    assert not prepare_session_docker_env(env, tmp_path / "private", session_id)

    assert env["PATH"] == path
    assert not (tmp_path / "private" / WRAPPER_DIR_NAME).exists()


def test_ending_a_session_prunes_only_its_stopped_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = tmp_path / "args.txt"
    removed = ["a" * 64, "b" * 64]
    output = "Deleted Containers:\\n" + "\\n".join(removed) + "\\n\\nTotal reclaimed space: 0B"
    real_bin = tmp_path / "real-bin"
    _fake_docker(real_bin, f"printf '%s\\n' \"$@\" > {calls}\nprintf '{output}\\n'")
    # A session wrapper earlier on PATH is skipped: the host calls the real CLI.
    wrapper_bin = tmp_path / "private" / WRAPPER_DIR_NAME
    _fake_docker(wrapper_bin, "echo wrapper >&2; exit 9")
    monkeypatch.setenv("PATH", f"{wrapper_bin}{os.pathsep}{real_bin}")

    assert remove_stopped_session_containers("conv_a") == 2

    # `container prune` never removes a running or paused container.
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "container",
        "prune",
        "--force",
        "--filter",
        "label=omnigent.session_id=conv_a",
    ]


@pytest.mark.parametrize("case", ["unsafe-id", "no-docker", "daemon-down"])
def test_nothing_is_removed_when_pruning_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    calls = tmp_path / "args.txt"
    real_bin = tmp_path / "real-bin"
    _fake_docker(
        real_bin,
        f"printf '%s\\n' \"$@\" > {calls}\necho 'Cannot connect to the Docker daemon' >&2; exit 1",
    )
    monkeypatch.setenv("PATH", str(tmp_path / "empty") if case == "no-docker" else str(real_bin))

    session_id = "conv a" if case == "unsafe-id" else "conv_a"
    assert remove_stopped_session_containers(session_id) == 0
    assert calls.exists() is (case == "daemon-down")
