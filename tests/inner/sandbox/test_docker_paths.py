"""Docker controls use one account-owned path across isolated worker homes."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.sandbox.docker_paths import docker_control_root, ensure_docker_control_root

pwd = pytest.importorskip("pwd")


@pytest.fixture
def account_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path.resolve() / "account"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(home)))
    return home


def test_control_root_reserves_a_private_account_directory(account_home: Path) -> None:
    control = account_home / ".omnigent-docker"
    assert docker_control_root() == control
    assert ensure_docker_control_root() == control
    assert control.stat().st_uid == os.getuid()
    assert stat.S_IMODE(control.stat().st_mode) == 0o700
    assert ensure_docker_control_root() == control


@pytest.mark.parametrize("application_mode", [0o755, 0o775])
def test_control_root_is_independent_of_application_permissions(
    account_home: Path, application_mode: int
) -> None:
    account_home.chmod(0o755)
    application = account_home / ".omnigent"
    application.mkdir()
    application.chmod(application_mode)
    assert ensure_docker_control_root() == account_home / ".omnigent-docker"
    assert stat.S_IMODE(application.stat().st_mode) == application_mode


@pytest.mark.parametrize("worker", ["runner", "native"])
def test_control_root_is_identical_in_workers_with_isolated_homes(
    tmp_path: Path, worker: str
) -> None:
    expected = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".omnigent-docker"
    isolated_home = tmp_path / worker
    environment = {
        **os.environ,
        "HOME": str(isolated_home),
        "XDG_CACHE_HOME": str(isolated_home / "cache"),
        "XDG_RUNTIME_DIR": str(isolated_home / "run"),
    }
    # A fresh interpreter catches environment-derived paths cached at import time.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.sandbox.docker_paths import docker_control_root; "
            "print(docker_control_root())",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert Path(result.stdout.strip()) == docker_control_root() == expected
    assert not isolated_home.exists()


@pytest.mark.parametrize("home", ["relative", "/home/../account"])
def test_control_root_rejects_an_ambiguous_account_home(
    monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=home))
    with pytest.raises(OSError, match="absolute account home"):
        docker_control_root()


@pytest.mark.parametrize("component", ["home", "control"])
@pytest.mark.parametrize(
    "kind", ["symlink", "file", "group-writable", "world-writable", "foreign"]
)
def test_control_root_rejects_unsafe_precreated_components(
    account_home: Path, monkeypatch: pytest.MonkeyPatch, component: str, kind: str
) -> None:
    control = docker_control_root()
    directory = {
        "home": account_home,
        "control": control,
    }[component]
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory == account_home:
        directory.rmdir()
    if kind == "symlink":
        target = account_home.parent / "outside"
        target.mkdir(mode=0o700)
        directory.symlink_to(target, target_is_directory=True)
    elif kind == "file":
        directory.write_text("occupied")
    else:
        directory.mkdir(mode=0o700)
        if kind in {"group-writable", "world-writable"}:
            directory.chmod(0o770 if kind == "group-writable" else 0o707)
        else:
            original_lstat = Path.lstat

            def foreign_owner(path: Path, *args, **kwargs):
                status = original_lstat(path, *args, **kwargs)
                if path == directory:
                    return SimpleNamespace(st_mode=status.st_mode, st_uid=os.getuid() + 1)
                return status

            monkeypatch.setattr(Path, "lstat", foreign_owner)
    with pytest.raises(OSError):
        ensure_docker_control_root()
    if kind == "symlink":
        assert not list(target.iterdir())
    if directory != control:
        assert not control.exists()


def test_control_root_requires_private_permissions_on_existing_controls(
    account_home: Path,
) -> None:
    control = docker_control_root()
    control.mkdir(parents=True, mode=0o755)
    control.chmod(0o755)
    with pytest.raises(OSError, match="private, owned"):
        ensure_docker_control_root()


@pytest.mark.parametrize("kind", ["symlink", "writable", "foreign"])
def test_control_root_rejects_unsafe_ancestors_above_the_home(
    account_home: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    parent = account_home.parent
    if kind == "symlink":
        original = parent.with_name(parent.name + "-original")
        parent.rename(original)
        parent.symlink_to(original, target_is_directory=True)
    elif kind == "writable":
        parent.chmod(0o777)
    else:
        original_lstat = Path.lstat

        def foreign_owner(path: Path, *args, **kwargs):
            status = original_lstat(path, *args, **kwargs)
            if path == parent:
                return SimpleNamespace(st_mode=status.st_mode, st_uid=os.getuid() + 1)
            return status

        monkeypatch.setattr(Path, "lstat", foreign_owner)
    with pytest.raises(OSError, match="safe, owned parent"):
        ensure_docker_control_root()
    assert not docker_control_root().exists()
