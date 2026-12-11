"""Tests for the space preview's build step in ``setup.py``, through the real build entry point."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_setup_web_ui_build import _load_setup_module

GENERATED = ("sdk_runtime.js", "design_kit.css", "frame_contract.json")


def _run_build(module, build_lib: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs ``_GenerateBuildInfo.run`` as setuptools does, with only the file-system and
    subprocess-heavy steps stubbed; the space preview step is the real one."""
    base = module._GenerateBuildInfo.__mro__[1]
    monkeypatch.setattr(base, "run", lambda self: None, raising=False)
    for step in ("_build_web_ui", "_write_build_info", "_bundle_examples", "_bundle_scripts"):
        monkeypatch.setattr(module._GenerateBuildInfo, step, lambda self: None)
    build = module._GenerateBuildInfo.__new__(module._GenerateBuildInfo)
    build.build_lib = str(build_lib)
    module._GenerateBuildInfo.run(build)


def _scripts(build_lib: Path) -> Path:
    return build_lib / "omnigent" / "resources" / "skills" / "space" / "scripts"


def test_the_skipped_ui_build_still_writes_the_generated_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_setup_module()
    if not (Path(module._REPO_ROOT) / "web" / "src" / "spaces").is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    monkeypatch.setenv("OMNIGENT_SKIP_WEB_UI", "true")
    _run_build(module, tmp_path, monkeypatch)
    for name in GENERATED:
        assert (_scripts(tmp_path) / name).is_file(), name
    assert "(function (config)" in (_scripts(tmp_path) / "sdk_runtime.js").read_text()


def test_a_build_without_web_sources_skips_the_preview_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An sdist without web/ has nothing to generate from: nothing is written and nothing fails.
    module = _load_setup_module()
    sdist_root = tmp_path / "sdist"
    sdist_root.mkdir()
    monkeypatch.setattr(module, "_REPO_ROOT", sdist_root)
    build_lib = tmp_path / "build_lib"
    _run_build(module, build_lib, monkeypatch)
    assert not _scripts(build_lib).exists()
