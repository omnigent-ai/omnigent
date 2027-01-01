"""Small conformance entry point for extension package tests."""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import Version

from omnigent.extensions.api import ExtensionManifest
from omnigent.extensions.assets import ExtensionAssetError, ResolvedBundle, resolve_bundle
from omnigent.extensions.registry import (
    ENTRY_POINT_GROUP,
    load_entry_point_manifest,
    validate_manifest,
)

_logger = logging.getLogger(__name__)


def _validate_project_metadata(manifest: ExtensionManifest, project_root: Path) -> None:
    project_file = project_root / "pyproject.toml"
    try:
        project = tomllib.loads(project_file.read_text(encoding="utf-8"))["project"]
        distribution = str(project["name"])
        version = str(project["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        raise ExtensionAssetError(f"could not read extension project metadata: {exc}") from exc
    if canonicalize_name(distribution) != canonicalize_name(manifest.distribution):
        raise ExtensionAssetError("manifest distribution does not match pyproject.toml")
    if Version(version) != Version(manifest.version):
        raise ExtensionAssetError("manifest version does not match pyproject.toml")


def _validate_installed_metadata(manifest: ExtensionManifest, package: str) -> None:
    try:
        distribution = importlib.metadata.distribution(manifest.distribution)
    except importlib.metadata.PackageNotFoundError as exc:
        raise ExtensionAssetError(
            f"installed distribution {manifest.distribution!r} is unavailable"
        ) from exc
    if Version(distribution.version) != Version(manifest.version):
        raise ExtensionAssetError("manifest version does not match installed distribution")
    top_level = distribution.read_text("top_level.txt") or ""
    if package not in {line.strip() for line in top_level.splitlines()}:
        raise ExtensionAssetError("asset package is not owned by the manifest distribution")


def check_extension_package(
    manifest: ExtensionManifest,
    *,
    package: str | None = None,
    package_root: Path | None = None,
    project_root: Path | None = None,
) -> ResolvedBundle | None:
    """Validate a manifest, distribution identity, and optional browser bundle."""
    validate_manifest(manifest)
    if package_root is not None:
        if project_root is None:
            raise ExtensionAssetError("project_root is required with package_root")
        _validate_project_metadata(manifest, project_root)
    elif package is not None:
        _validate_installed_metadata(manifest, package)
    if manifest.entrypoints.browser is None:
        return None
    return resolve_bundle(manifest, package=package, root_override=package_root)


@dataclass(frozen=True)
class ProjectEntryPointCheck:
    """The outcome of checking one ``omnigent.extensions`` entry point in a source tree."""

    entry_point: str
    manifest: ExtensionManifest | None = None
    bundle: ResolvedBundle | None = None
    error: str | None = None


def _project_entry_points(project_root: Path) -> dict[str, str]:
    try:
        project = tomllib.loads((project_root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ExtensionAssetError(f"could not read pyproject.toml: {exc}") from exc
    declared: dict[str, object] = project
    keys: list[str] = []
    for key in ("project", "entry-points", ENTRY_POINT_GROUP):
        keys.append(key)
        table = declared.get(key, {})
        if not isinstance(table, dict):
            raise ExtensionAssetError(f"`{'.'.join(keys)}` in pyproject.toml must be a table")
        declared = table
    if not declared:
        raise ExtensionAssetError(f"pyproject.toml declares no {ENTRY_POINT_GROUP!r} entry points")
    return {str(name): str(target) for name, target in declared.items()}


def _import_source_root(project_root: Path, package: str) -> Path:
    """The folder that holds ``package``: ``src/`` for a src layout, else the project root."""
    for candidate in (project_root / "src", project_root):
        if (candidate / package).is_dir() or (candidate / f"{package}.py").is_file():
            return candidate
    raise ExtensionAssetError(f"package {package!r} is not in {project_root} or its src/ folder")


def _check_project_entry_point(
    project_root: Path, entry_point: importlib.metadata.EntryPoint
) -> ProjectEntryPointCheck:
    package = entry_point.module.split(".")[0]
    source_root = _import_source_root(project_root, package)
    sys.path.insert(0, str(source_root))
    try:
        module = importlib.import_module(entry_point.module)
        # A same-named module imported earlier from elsewhere is reused by the import;
        # reject it before its factory runs.
        module_file = Path(module.__file__ or "").resolve()
        if not module_file.is_relative_to(source_root.resolve()):
            raise ExtensionAssetError(
                f"{entry_point.module} was already imported from {module_file}"
            )
        manifest = load_entry_point_manifest(entry_point)
    finally:
        sys.path.remove(str(source_root))
    package_root = source_root / package
    # The server serves bundles only from a regular package (see ``assets._resource_root``).
    if manifest.entrypoints.browser is not None and not (package_root / "__init__.py").is_file():
        raise ExtensionAssetError("extension asset root must be a regular package")
    bundle = check_extension_package(
        manifest, package_root=package_root, project_root=project_root
    )
    return ProjectEntryPointCheck(
        entry_point=f"{entry_point.name} = {entry_point.value}", manifest=manifest, bundle=bundle
    )


def check_extension_project(project_root: Path) -> list[ProjectEntryPointCheck]:
    """Check every extension an uninstalled source tree declares, as the server would load it.

    Imports each ``omnigent.extensions`` entry point from the project's own files,
    so it runs the author's code. One failing entry point does not stop the others.

    :param project_root: Folder holding the extension's ``pyproject.toml``.
    :raises ExtensionAssetError: If the project declares no extension entry points.
    """
    results = []
    for name, target in _project_entry_points(project_root).items():
        entry_point = importlib.metadata.EntryPoint(
            name=name, value=target, group=ENTRY_POINT_GROUP
        )
        try:
            results.append(_check_project_entry_point(project_root, entry_point))
        # The author's code may raise anything, or exit; report it and check the rest.
        except (Exception, SystemExit) as exc:
            _logger.warning("could not check extension entry point %s", target, exc_info=True)
            error = f"exited with status {exc.code}" if isinstance(exc, SystemExit) else str(exc)
            results.append(ProjectEntryPointCheck(entry_point=f"{name} = {target}", error=error))
    return results
