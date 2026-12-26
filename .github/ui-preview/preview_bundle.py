"""Pack the omnigent wheel for the UI Preview app and unpack it at start.

The omnigent wheel is over the 10 MB Databricks Apps file cap, so the preview
uploads the wheel's files as one xz archive. ``app.py`` unpacks it before
anything imports omnigent. The UI Preview Build workflow runs the CLI here to
prepare the app directory and to check every uploaded file against the cap.

Standard library only: ``app.py`` imports this module before omnigent is on
``sys.path``.
"""

from __future__ import annotations

import argparse
import io
import json
import lzma
import re
import shutil
import sys
import tarfile
import zipfile
from collections.abc import Sequence
from pathlib import Path

PACKAGE_ARCHIVE_NAME = "omnigent-package.tar.xz"
# The prebuilt web SPA; xz keeps it under the upload cap, where gzip no longer does.
SPA_ARCHIVE_NAME = "build.tar.xz"
# Databricks Apps rejects any single uploaded file over 10 MiB.
UPLOAD_LIMIT_BYTES = 10 * 1024 * 1024
_XZ_PRESET = 6
_REQUIRES_DIST = "Requires-Dist: "
_EXTRA_MARKER = re.compile(r"\bextra\b")
_REQUIREMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Wheels that are installed from disk. omnigent itself is packed, not installed.
_LOCAL_WHEEL_GLOBS = {
    "omnigent-client": "omnigent_client-*.whl",
    "omnigent-ui-sdk": "omnigent_ui_sdk-*.whl",
}
_OMNIGENT_WHEEL_GLOB = "omnigent-*.whl"
# omnigent-client pins omnigent. The code comes from the archive, so uv drops
# that requirement and never installs an omnigent distribution.
_OMNIGENT_OVERRIDE = "omnigent; python_version < '0'"


class PackageArchiveError(RuntimeError):
    """The package archive is missing, damaged, or did not unpack completely."""


def pack_wheel(wheel: Path, archive: Path) -> None:
    """Write every file the wheel installs, dist-info included, to an xz tar."""
    with (
        zipfile.ZipFile(wheel) as source,
        tarfile.open(archive, "w:xz", preset=_XZ_PRESET) as target,
    ):
        for info in source.infolist():
            if info.is_dir():
                continue
            data = source.read(info)
            member = tarfile.TarInfo(info.filename)
            member.size = len(data)
            # Keep the wheel's mode bits so executable scripts stay executable.
            member.mode = (info.external_attr >> 16) & 0o777 or 0o644
            target.addfile(member, io.BytesIO(data))


def unpack_package_archive(archive: Path, destination: Path) -> Path:
    """Unpack ``archive`` into ``destination`` in one step, or raise.

    A tree left by an earlier start is removed first. The archive is staged
    beside ``destination`` and renamed into place only after every member
    extracted, so a failure never leaves a partial package behind.
    """
    staging = destination.with_name(destination.name + ".partial")
    shutil.rmtree(destination, ignore_errors=True)
    shutil.rmtree(staging, ignore_errors=True)
    if not archive.is_file():
        raise PackageArchiveError(f"package archive not found: {archive}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        _extract_complete_package(archive, staging)
        staging.rename(destination)
    except (OSError, EOFError, lzma.LZMAError, tarfile.TarError, ValueError) as error:
        shutil.rmtree(staging, ignore_errors=True)
        raise PackageArchiveError(f"could not unpack {archive.name}: {error}") from error
    return destination


def _extract_complete_package(archive: Path, staging: Path) -> None:
    staging.mkdir()
    with tarfile.open(archive, "r:xz") as source:
        source.extractall(staging, filter="data")
        # tarfile stops at the end-of-archive blocks; read on so the xz
        # integrity check covers the whole stream.
        while source.fileobj.read(1 << 20):
            pass
    if not (staging / "omnigent" / "__init__.py").is_file():
        raise ValueError("the archive has no omnigent/__init__.py")


def runtime_requirements(wheel: Path) -> list[str]:
    """Return the wheel's Requires-Dist entries that a default install needs."""
    with zipfile.ZipFile(wheel) as source:
        metadata_name = next(
            name for name in source.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = source.read(metadata_name).decode("utf-8")
    requirements = []
    for line in metadata.splitlines():
        if not line.startswith(_REQUIRES_DIST):
            continue
        requirement = line[len(_REQUIRES_DIST) :]
        _, _, marker = requirement.partition(";")
        if not _EXTRA_MARKER.search(marker):
            requirements.append(requirement)
    return requirements


def _normalized_name(requirement: str) -> str:
    match = _REQUIREMENT_NAME.match(requirement)
    if match is None:
        raise ValueError(f"not a requirement: {requirement!r}")
    return re.sub(r"[-_.]+", "-", match.group(0)).lower()


def app_pyproject(requirements: Sequence[str], local_wheels: dict[str, str]) -> str:
    """Return the app's pyproject.toml: runtime requirements plus local SDK wheels."""
    present = {_normalized_name(requirement) for requirement in requirements}
    dependencies = [
        *requirements,
        *(name for name in local_wheels if _normalized_name(name) not in present),
    ]
    lines = [
        "[project]",
        'name = "omnigent-ui-preview"',
        'version = "0.0.0"',
        'requires-python = ">=3.12,<3.13"',
        "dependencies = [",
        *(f"  {json.dumps(dependency)}," for dependency in dependencies),
        "]",
        "",
        "[tool.uv]",
        "# omnigent's code is unpacked from the archive at start, so the omnigent",
        "# requirement of omnigent-client is overridden to never apply here.",
        f"override-dependencies = [{json.dumps(_OMNIGENT_OVERRIDE)}]",
        "",
        "[tool.uv.sources]",
        *(
            f"{name} = {{ path = {json.dumps('./' + filename)} }}"
            for name, filename in local_wheels.items()
        ),
    ]
    return "\n".join(lines) + "\n"


def _only_match(directory: Path, pattern: str) -> Path:
    hits = sorted(directory.glob(pattern))
    if len(hits) != 1:
        raise ValueError(f"expected exactly one {pattern} in {directory}, found {len(hits)}")
    return hits[0]


def prepare_app_directory(dist: Path, app_dir: Path) -> None:
    """Write the package archive, SDK wheels and pyproject.toml into ``app_dir``.

    The omnigent wheel is not copied: it is over the upload cap.
    """
    omnigent_wheel = _only_match(dist, _OMNIGENT_WHEEL_GLOB)
    pack_wheel(omnigent_wheel, app_dir / PACKAGE_ARCHIVE_NAME)
    local_wheels = {}
    for name, pattern in _LOCAL_WHEEL_GLOBS.items():
        wheel = _only_match(dist, pattern)
        shutil.copy2(wheel, app_dir / wheel.name)
        local_wheels[name] = wheel.name
    pyproject = app_pyproject(runtime_requirements(omnigent_wheel), local_wheels)
    (app_dir / "pyproject.toml").write_text(pyproject)


def oversize_uploads(directory: Path, limit: int = UPLOAD_LIMIT_BYTES) -> list[Path]:
    """Return every file under ``directory`` larger than ``limit`` bytes."""
    if not directory.is_dir():
        raise ValueError(f"not a directory: {directory}")
    return sorted(
        path for path in directory.rglob("*") if path.is_file() and path.stat().st_size > limit
    )


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="fill APP_DIR from the wheels in DIST")
    prepare.add_argument("dist", type=Path)
    prepare.add_argument("app_dir", type=Path)
    check = commands.add_parser("check-uploads", help="fail on any file over the upload cap")
    check.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare_app_directory(args.dist, args.app_dir)
            return 0
        oversize = oversize_uploads(args.directory)
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    for path in oversize:
        size = path.stat().st_size
        name = path.relative_to(args.directory)
        print(
            f"::error::{name} is {size} bytes, over the {UPLOAD_LIMIT_BYTES}-byte upload cap",
            file=sys.stderr,
        )
    return 1 if oversize else 0


if __name__ == "__main__":
    sys.exit(_main())
