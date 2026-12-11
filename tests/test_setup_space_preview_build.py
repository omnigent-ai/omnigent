"""Tests for the space preview's build step in ``setup.py``."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

import pytest

GENERATED = ("sdk_runtime.js", "design_kit.css", "frame_contract.json")


def _load_setup_module() -> ModuleType:
    """Load repo-root ``setup.py`` without running the real ``setup()`` (see
    ``test_setup_web_ui_build.py``)."""
    path = Path(__file__).resolve().parents[1] / "setup.py"
    spec = importlib.util.spec_from_file_location("_omnigent_setup_space_preview", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    setuptools = ModuleType("setuptools")
    setuptools.setup = mock.Mock()  # type: ignore[attr-defined]
    setuptools_command = ModuleType("setuptools.command")
    setuptools_build_py = ModuleType("setuptools.command.build_py")
    setuptools_build_py.build_py = type("build_py", (), {})  # type: ignore[attr-defined]
    with mock.patch.dict(
        sys.modules,
        {
            "setuptools": setuptools,
            "setuptools.command": setuptools_command,
            "setuptools.command.build_py": setuptools_build_py,
        },
    ):
        spec.loader.exec_module(module)
    return module


def _build_py_for(build_lib: Path) -> SimpleNamespace:
    return SimpleNamespace(build_lib=str(build_lib))


def _scripts(build_lib: Path) -> Path:
    return build_lib / "omnigent" / "resources" / "skills" / "space" / "scripts"


def test_build_puts_the_generated_files_into_build_lib(tmp_path: Path) -> None:
    module = _load_setup_module()
    if not (Path(module._REPO_ROOT) / "web" / "src" / "spaces").is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    module._GenerateBuildInfo._bundle_space_preview(_build_py_for(tmp_path))
    for name in GENERATED:
        assert (_scripts(tmp_path) / name).is_file(), name
    assert "(function (config)" in (_scripts(tmp_path) / "sdk_runtime.js").read_text()


def test_build_writes_the_files_even_with_the_web_ui_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_setup_module()
    if not (Path(module._REPO_ROOT) / "web" / "src" / "spaces").is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    monkeypatch.setenv("OMNIGENT_SKIP_WEB_UI", "true")
    module._GenerateBuildInfo._bundle_space_preview(_build_py_for(tmp_path))
    assert (_scripts(tmp_path) / "frame_contract.json").is_file()


def test_build_skips_quietly_without_web_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An sdist without web/ has no sources to generate from: nothing is written, nothing fails.
    module = _load_setup_module()
    sdist_root = tmp_path / "sdist"
    sdist_root.mkdir()
    monkeypatch.setattr(module, "_REPO_ROOT", sdist_root)
    build_lib = tmp_path / "build_lib"
    module._GenerateBuildInfo._bundle_space_preview(_build_py_for(build_lib))
    assert not build_lib.exists()
