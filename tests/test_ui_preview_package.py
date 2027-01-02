"""Guards the UI Preview package archive: packing, startup unpacking, and the upload cap.

The omnigent wheel is over the Databricks Apps 10 MB file cap, so the preview
ships its files as an xz archive that app.py unpacks before importing omnigent.
These tests pin the packing, the fail-loud unpacking, the pyproject that uv
locks, the upload check, and the workflow steps that run them.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_PREVIEW_DIR = _ROOT / ".github" / "ui-preview"
_WORKFLOW = _ROOT / ".github" / "workflows" / "ui-preview-build.yml"
_OMNIGENT_WHEEL_NAME = "omnigent-0.28.0.dev0-py3-none-any.whl"
_CLIENT_WHEEL_NAME = "omnigent_client-0.28.0.dev0-py3-none-any.whl"
_SDK_WHEEL_NAME = "omnigent_ui_sdk-0.28.0.dev0-py3-none-any.whl"
# Size of the omnigent wheel that the build produced before the archive existed.
_TODAY_WHEEL_BYTES = 10_793_698


def _load_bundle():
    spec = importlib.util.spec_from_file_location(
        "ui_preview_bundle_test", _PREVIEW_DIR / "preview_bundle.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bundle = _load_bundle()


def _sparse(path: Path, size: int) -> Path:
    with path.open("wb") as handle:
        handle.truncate(size)
    return path


def _write_wheel(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as wheel:
        for name, data in members.items():
            wheel.writestr(name, data)
    return path


def _omnigent_wheel(directory: Path) -> Path:
    metadata = "\n".join(
        [
            "Metadata-Version: 2.4",
            "Name: omnigent",
            "Version: 0.28.0.dev0",
            "Requires-Dist: omnigent-client==0.28.0.dev0",
            "Requires-Dist: pyyaml<7,>=6.0",
            'Requires-Dist: pexpect<5,>=4.9; platform_system != "Windows"',
            'Requires-Dist: psycopg[binary]<4,>=3.1; extra == "postgres"',
            "Requires-Dist: omnigent-ui-sdk==0.28.0.dev0",
            "",
        ]
    )
    return _write_wheel(
        directory / _OMNIGENT_WHEEL_NAME,
        {
            "omnigent/__init__.py": b'__version__ = "0.28.0.dev0"\n',
            "omnigent/py.typed": b"",
            "omnigent/server/static/api_only_landing.html": b"<!doctype html>",
            "omnigent-0.28.0.dev0.dist-info/METADATA": metadata.encode(),
            "omnigent-0.28.0.dev0.dist-info/entry_points.txt": b"[console_scripts]\n",
            "omnigent-0.28.0.dev0.dist-info/RECORD": b"",
        },
    )


def _run_bundle(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_PREVIEW_DIR / "preview_bundle.py"), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_upload_cap_refuses_a_file_over_the_limit_and_allows_exactly_the_limit(
    tmp_path: Path,
) -> None:
    limit = bundle.UPLOAD_LIMIT_BYTES
    _sparse(tmp_path / "at-limit.bin", limit)
    over = _sparse(tmp_path / "over.bin", limit + 1)

    assert bundle.oversize_uploads(tmp_path) == [over]


def test_upload_cap_refuses_todays_oversize_wheel_layout(tmp_path: Path) -> None:
    """Before the archive, the app directory held the omnigent wheel itself."""
    wheel = _sparse(tmp_path / _OMNIGENT_WHEEL_NAME, _TODAY_WHEEL_BYTES)
    _write_wheel(tmp_path / _CLIENT_WHEEL_NAME, {"omnigent_client/__init__.py": b""})
    _sparse(tmp_path / bundle.SPA_ARCHIVE_NAME, 1024)

    assert bundle.oversize_uploads(tmp_path) == [wheel]
    result = _run_bundle("check-uploads", str(tmp_path))
    assert result.returncode == 1
    assert f"::error::{_OMNIGENT_WHEEL_NAME} is {_TODAY_WHEEL_BYTES} bytes" in result.stderr


def test_package_archive_holds_exactly_the_files_the_wheel_installs(tmp_path: Path) -> None:
    wheel = _omnigent_wheel(tmp_path)
    archive = tmp_path / bundle.PACKAGE_ARCHIVE_NAME
    bundle.pack_wheel(wheel, archive)

    unpacked = bundle.unpack_package_archive(archive, tmp_path / "omnigent-package")

    with zipfile.ZipFile(wheel) as source:
        expected = {
            info.filename: source.read(info) for info in source.infolist() if not info.is_dir()
        }
    actual = {
        path.relative_to(unpacked).as_posix(): path.read_bytes()
        for path in unpacked.rglob("*")
        if path.is_file()
    }
    assert actual == expected
    assert "omnigent-0.28.0.dev0.dist-info/METADATA" in actual


def test_package_archive_keeps_each_wheel_member_mode(tmp_path: Path) -> None:
    wheel = tmp_path / _OMNIGENT_WHEEL_NAME
    modes = {
        "omnigent/harnesses/claude_native/shells/bash": 0o755,
        "omnigent/__init__.py": 0o644,
    }
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as source:
        for name, mode in modes.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o100000 | mode) << 16
            source.writestr(info, b"#!/bin/sh\n")
    archive = tmp_path / bundle.PACKAGE_ARCHIVE_NAME
    bundle.pack_wheel(wheel, archive)

    unpacked = bundle.unpack_package_archive(archive, tmp_path / "omnigent-package")

    actual = {name: (unpacked / name).stat().st_mode & 0o777 for name in modes}
    assert actual == modes


def _damage(archive: Path, kind: str) -> None:
    if kind == "missing":
        archive.unlink(missing_ok=True)
    elif kind == "not-xz":
        archive.write_bytes(b"this is not an archive")
    elif kind == "truncated":
        data = archive.read_bytes()
        archive.write_bytes(data[: len(data) // 2])
    elif kind == "bad-footer":
        # The xz footer comes after tar's end-of-archive blocks, so only a read
        # to the end of the stream reaches its CRC.
        data = bytearray(archive.read_bytes())
        data[-12] ^= 0xFF
        archive.write_bytes(bytes(data))
    elif kind == "no-package":
        other = archive.parent / "other.py"
        other.write_text("x = 1\n")
        with tarfile.open(archive, "w:xz") as tar:
            tar.add(other, arcname="other.py")
    else:
        raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["missing", "not-xz", "truncated", "bad-footer", "no-package"])
def test_unpack_refuses_a_damaged_archive_and_leaves_no_partial_package(
    tmp_path: Path, kind: str
) -> None:
    archive = tmp_path / bundle.PACKAGE_ARCHIVE_NAME
    bundle.pack_wheel(_omnigent_wheel(tmp_path), archive)
    _damage(archive, kind)
    destination = tmp_path / "omnigent-package"
    stale = destination / "omnigent" / "__init__.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale from an earlier start\n")

    with pytest.raises(bundle.PackageArchiveError):
        bundle.unpack_package_archive(archive, destination)

    assert not destination.exists()
    assert not destination.with_name(destination.name + ".partial").exists()


def test_runtime_requirements_skip_entries_that_need_an_extra(tmp_path: Path) -> None:
    assert bundle.runtime_requirements(_omnigent_wheel(tmp_path)) == [
        "omnigent-client==0.28.0.dev0",
        "pyyaml<7,>=6.0",
        'pexpect<5,>=4.9; platform_system != "Windows"',
        "omnigent-ui-sdk==0.28.0.dev0",
    ]


def test_prepare_writes_an_app_that_uv_locks_without_the_omnigent_wheel(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    _omnigent_wheel(dist)
    _write_wheel(dist / _CLIENT_WHEEL_NAME, {"omnigent_client/__init__.py": b""})
    _write_wheel(dist / _SDK_WHEEL_NAME, {"omnigent_ui_sdk/__init__.py": b""})
    app_dir = tmp_path / "app-deploy"
    app_dir.mkdir()

    bundle.prepare_app_directory(dist, app_dir)

    assert sorted(path.name for path in app_dir.iterdir()) == [
        bundle.PACKAGE_ARCHIVE_NAME,
        _CLIENT_WHEEL_NAME,
        _SDK_WHEEL_NAME,
        "pyproject.toml",
    ]
    project = tomllib.loads((app_dir / "pyproject.toml").read_text())
    assert project["project"]["dependencies"] == [
        "omnigent-client==0.28.0.dev0",
        "pyyaml<7,>=6.0",
        'pexpect<5,>=4.9; platform_system != "Windows"',
        "omnigent-ui-sdk==0.28.0.dev0",
    ]
    assert project["tool"]["uv"]["override-dependencies"] == ["omnigent; python_version < '0'"]
    assert project["tool"]["uv"]["sources"] == {
        "omnigent-client": {"path": f"./{_CLIENT_WHEEL_NAME}"},
        "omnigent-ui-sdk": {"path": f"./{_SDK_WHEEL_NAME}"},
    }


@pytest.mark.parametrize("kind", ["missing", "corrupt"])
def test_app_stops_with_a_clear_error_when_the_package_archive_is_unusable(
    tmp_path: Path, kind: str
) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    shutil.copy2(_PREVIEW_DIR / "app.py", app_dir / "app.py")
    shutil.copy2(_PREVIEW_DIR / "preview_bundle.py", app_dir / "preview_bundle.py")
    if kind == "corrupt":
        (app_dir / bundle.PACKAGE_ARCHIVE_NAME).write_bytes(b"not an archive")
    work_dir = tmp_path / "work"

    result = subprocess.run(
        [sys.executable, str(app_dir / "app.py")],
        env={"PATH": os.environ["PATH"], "OMNIGENT_PREVIEW_WORKDIR": str(work_dir)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 1
    assert "UI preview cannot start: " in result.stderr
    assert "Traceback" not in result.stderr
    assert not (work_dir / "omnigent-package").exists()


def test_app_unpacks_the_package_before_anything_imports_omnigent() -> None:
    tree = ast.parse((_PREVIEW_DIR / "app.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            continue
        assert not any(module.split(".")[0] == "omnigent" for module in modules)
    main = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    calls = [
        node
        for node in ast.walk(main)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    names = [call.func.id for call in sorted(calls, key=lambda call: call.lineno)]
    assert names.index("_unpack_package") < names.index("_extract_spa")


def test_preview_build_packs_the_wheel_and_checks_every_upload_before_locking() -> None:
    steps = yaml.safe_load(_WORKFLOW.read_text())["jobs"]["build"]["steps"]
    prepare = next(step for step in steps if step.get("name") == "Prepare app files")
    upload = next(step for step in steps if step.get("name") == "Upload app files")
    run = prepare["run"]

    assert "dist/*.whl" not in run
    assert "preview_bundle.py prepare dist /tmp/app-deploy" in run
    assert "preview_bundle.py check-uploads /tmp/app-deploy" in run
    assert run.index("prepare dist") < run.index("check-uploads") < run.index("uv lock")
    assert run.rindex("check-uploads") > run.index("uv lock")
    package_ui = next(step for step in steps if step.get("name") == "Package UI assets")["run"]
    # The SPA is packed as xz under the name app.py extracts, then uploaded and size-checked.
    assert f"tar cJf /tmp/{bundle.SPA_ARCHIVE_NAME} " in package_ui
    assert f"cp /tmp/{bundle.SPA_ARCHIVE_NAME} /tmp/app-deploy/" in run
    assert run.index(bundle.SPA_ARCHIVE_NAME) < run.index("check-uploads")
    assert steps.index(prepare) < steps.index(upload)
