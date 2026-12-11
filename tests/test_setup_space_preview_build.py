"""Build coverage for the space preview's generated assets: the sdist, a wheel built from that
sdist, and the bundler step in ``setup.py``. The sdist-to-wheel check is the artifact guarantee;
the bundler tests state what the build step does with web/ present and absent.

The sdist and wheel builds use the test interpreter's setuptools when it has one: the build then
runs offline (``--no-build-isolation``). Without setuptools there, uv's default isolated build
fetches the build backend from the package index, which CI has. Nothing is skipped for a network
failure."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from tests.test_setup_web_ui_build import _load_setup_module

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = "omnigent/resources/skills/space/scripts"
GENERATED = ("sdk_runtime.js", "design_kit.css", "frame_contract.json")
UV = shutil.which("uv")


def _build_flags() -> list[str]:
    """``--no-build-isolation`` against the test interpreter when it has setuptools, else nothing:
    uv then builds in an isolated environment and fetches setuptools from the index."""
    probe = subprocess.run(
        [sys.executable, "-c", "import setuptools"], capture_output=True, timeout=60
    )
    if probe.returncode == 0:
        return ["--no-build-isolation", "--python", sys.executable]
    return []


def _skill_files_in_checkout() -> set[str]:
    skill = REPO_ROOT / "omnigent" / "resources" / "skills" / "space"
    return {
        path.relative_to(REPO_ROOT / "omnigent" / "resources" / "skills").as_posix()
        for path in skill.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


@pytest.mark.skipif(UV is None, reason="uv builds the sdist and the wheel")
def test_a_wheel_built_from_the_sdist_carries_every_preview_file(tmp_path: Path) -> None:
    if not (REPO_ROOT / "web" / "src" / "spaces").is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    env = {**os.environ, "OMNIGENT_SKIP_WEB_UI": "true"}
    subprocess.run(
        [
            UV,
            "build",
            *_build_flags(),
            "--sdist",
            "--out-dir",
            str(tmp_path / "sdist"),
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        timeout=600,
    )
    (sdist,) = (tmp_path / "sdist").glob("omnigent-*.tar.gz")
    with tarfile.open(sdist) as archive:
        sdist_names = archive.getnames()
    for name in GENERATED:
        assert any(item.endswith(f"{SCRIPTS}/{name}") for item in sdist_names), name
    subprocess.run(
        [
            UV,
            "build",
            *_build_flags(),
            "--wheel",
            "--out-dir",
            str(tmp_path / "wheel"),
            str(sdist),
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        timeout=600,
    )
    (wheel,) = (tmp_path / "wheel").glob("omnigent-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
    expected = {f"omnigent/resources/skills/{path}" for path in _skill_files_in_checkout()}
    missing = sorted(expected - wheel_names)
    assert missing == [], missing
    for name in GENERATED:
        assert f"omnigent/resources/skills/space/scripts/{name}" in wheel_names, name
    # Compiled files from a local run must not ship with the skill.
    assert not [name for name in wheel_names if "__pycache__" in name]


def _bundler(module, build_lib: Path):
    """A build instance on which the bundler step runs directly, without ``run``."""
    build = module._GenerateBuildInfo.__new__(module._GenerateBuildInfo)
    build.build_lib = str(build_lib)
    return build


def test_the_skipped_ui_build_run_writes_the_three_assets_and_no_checkout_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drives ``_GenerateBuildInfo.run`` with OMNIGENT_SKIP_WEB_UI=true. Only the external tool
    boundaries are stubbed: the web build, the build-info writer (which writes into the source
    tree) and setuptools' own build_py ``run``. The example and script copies and the preview step
    are real."""
    module = _load_setup_module()
    if not (Path(module._REPO_ROOT) / "web" / "src" / "spaces").is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    monkeypatch.setenv("OMNIGENT_SKIP_WEB_UI", "true")
    base = module._GenerateBuildInfo.__mro__[1]
    monkeypatch.setattr(base, "run", lambda self: None, raising=False)
    monkeypatch.setattr(module._GenerateBuildInfo, "_build_web_ui", lambda self: None)
    monkeypatch.setattr(module._GenerateBuildInfo, "_write_build_info", lambda self: None)
    build = module._GenerateBuildInfo.__new__(module._GenerateBuildInfo)
    build.build_lib = str(tmp_path)
    build.run()
    scripts = tmp_path / "omnigent" / "resources" / "skills" / "space" / "scripts"
    for name in GENERATED:
        assert (scripts / name).is_file(), name
    assert "(function (config)" in (scripts / "sdk_runtime.js").read_text()
    # The checkout keeps no generated copy: the build writes into build_lib only.
    assert not [name for name in GENERATED if (REPO_ROOT / SCRIPTS / name).exists()]


def test_the_bundler_writes_nothing_without_web_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An sdist build has no web/; the sdist already carries the copies, so the step does nothing.
    module = _load_setup_module()
    checkout_without_web = tmp_path / "sdist"
    checkout_without_web.mkdir()
    monkeypatch.setattr(module, "_REPO_ROOT", checkout_without_web)
    build_lib = tmp_path / "build_lib"
    _bundler(module, build_lib)._bundle_space_preview()
    assert not build_lib.exists()
