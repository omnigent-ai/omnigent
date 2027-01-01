from __future__ import annotations

import importlib
import sys
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.extensions import (
    EXTENSION_API_VERSION,
    ExtensionEntrypoints,
    ExtensionManifest,
    ExtensionPluginState,
    check_extension_project,
)
from omnigent.extensions.assets import ExtensionAssetError, ResolvedBundle


def _manifest() -> ExtensionManifest:
    return ExtensionManifest(
        id="acme.review",
        display_name="Review",
        distribution="acme-review",
        version="1.0.0",
        requires_omnigent=">=0.11,<1",
        extension_api=EXTENSION_API_VERSION,
    )


def test_extensions_list(monkeypatch) -> None:
    monkeypatch.setattr(
        "omnigent.extensions.plugin_state",
        lambda: ExtensionPluginState(manifests=(_manifest(),)),
    )

    result = CliRunner().invoke(cli, ["extensions", "list"])

    assert result.exit_code == 0
    assert "acme.review\t1.0.0\tReview" in result.output


def test_extensions_doctor_reports_resolved_bundle(monkeypatch) -> None:
    manifest = replace(
        _manifest(),
        entrypoints=ExtensionEntrypoints(browser="dist/extension.js"),
    )
    state = ExtensionPluginState(manifests=(manifest,))
    bundle = ResolvedBundle(
        extension_id=manifest.id,
        digest="a" * 64,
        assets=MappingProxyType({}),
    )
    monkeypatch.setattr("omnigent.extensions.plugin_state", lambda: state)
    monkeypatch.setattr(
        "omnigent.extensions.assets.resolve_bundle",
        lambda _manifest, **_kwargs: bundle,
    )

    result = CliRunner().invoke(cli, ["extensions", "doctor", manifest.id])

    assert result.exit_code == 0
    assert f"browser bundle: ok ({'a' * 64})" in result.output


def test_extensions_doctor_honors_development_override(monkeypatch, tmp_path) -> None:
    manifest = replace(
        _manifest(),
        entrypoints=ExtensionEntrypoints(browser="dist/extension.js"),
    )
    package_root = tmp_path / "package"
    (package_root / "dist").mkdir(parents=True)
    (package_root / "dist" / "extension.js").write_text("hello", encoding="utf-8")
    monkeypatch.setattr(
        "omnigent.extensions.plugin_state",
        lambda: ExtensionPluginState(manifests=(manifest,)),
    )
    monkeypatch.setenv(
        "OMNIGENT_EXTENSION_DEV_BUNDLES",
        f'{{"{manifest.id}": "{package_root}"}}',
    )

    result = CliRunner().invoke(cli, ["extensions", "doctor", manifest.id])

    assert result.exit_code == 0
    assert "development override" in result.output


def test_extensions_doctor_reports_invalid_development_override(monkeypatch) -> None:
    manifest = replace(
        _manifest(),
        entrypoints=ExtensionEntrypoints(browser="dist/extension.js"),
    )
    monkeypatch.setattr(
        "omnigent.extensions.plugin_state",
        lambda: ExtensionPluginState(manifests=(manifest,)),
    )
    monkeypatch.setenv("OMNIGENT_EXTENSION_DEV_BUNDLES", "not-json")

    result = CliRunner().invoke(cli, ["extensions", "doctor", manifest.id])

    assert result.exit_code == 1
    assert "Invalid development bundle override" in result.output


def test_extensions_doctor_rejects_unknown_extension(monkeypatch) -> None:
    monkeypatch.setattr(
        "omnigent.extensions.plugin_state",
        lambda: ExtensionPluginState(manifests=()),
    )

    result = CliRunner().invoke(cli, ["extensions", "doctor", "acme.missing"])

    assert result.exit_code == 1
    assert "not installed or was rejected" in result.output


def test_extensions_doctor_surfaces_load_error_for_rejected_extension(monkeypatch) -> None:
    monkeypatch.setattr(
        "omnigent.extensions.plugin_state",
        lambda: ExtensionPluginState(
            manifests=(),
            load_errors={"acme-review:review": "manifest version does not match distribution"},
        ),
    )

    result = CliRunner().invoke(cli, ["extensions", "doctor", "acme.review"])

    assert result.exit_code == 1
    assert (
        "rejected acme-review:review: manifest version does not match distribution"
        in result.output
    )
    assert "was rejected while loading" in result.output


_HELLO_PAGE = Path(__file__).parents[2] / "examples" / "extensions" / "hello-page"


def _manifest_source(*, browser: bool = False) -> str:
    """``plugin.py`` whose ``get_manifest`` builds ``acme.check``; ``browser`` adds a bundle."""
    entrypoints = (
        "entrypoints=ExtensionEntrypoints(browser='dist/extension.js'), " if browser else ""
    )
    return (
        "from omnigent.extensions import (\n"
        "    EXTENSION_API_VERSION, ExtensionEntrypoints, ExtensionManifest,\n"
        ")\n\n"
        "def get_manifest(version='1.0.0'):\n"
        "    return ExtensionManifest(\n"
        "        id='acme.check', display_name='Check', distribution='acme-check-ext',\n"
        "        version=version, requires_omnigent='>=0.11,<1',\n"
        f"        extension_api=EXTENSION_API_VERSION, {entrypoints}\n"
        "    )\n"
    )


def _write_extension_project(
    root: Path,
    package: str,
    plugin_source: str,
    entry_points: dict[str, str],
    *,
    flat: bool = False,
) -> Path:
    """``acme-check-ext`` 1.0.0 with ``package/plugin.py`` in ``src/``, or the root if ``flat``."""
    package_dir = (root if flat else root / "src") / package
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (package_dir / "plugin.py").write_text(plugin_source, encoding="utf-8")
    declared = "".join(f'{name} = "{target}"\n' for name, target in entry_points.items())
    (root / "pyproject.toml").write_text(
        '[project]\nname = "acme-check-ext"\nversion = "1.0.0"\n\n'
        f'[project.entry-points."omnigent.extensions"]\n{declared}',
        encoding="utf-8",
    )
    return root


@pytest.fixture
def forget_modules():
    """Call with a package name to drop its modules from ``sys.modules`` after the test."""
    packages: list[str] = []
    yield packages.append
    for name in [name for name in sys.modules if name.split(".")[0] in packages]:
        del sys.modules[name]


def test_extensions_check_accepts_reference_extension_source_tree(forget_modules) -> None:
    forget_modules("omnigent_hello_extension")

    result = CliRunner().invoke(cli, ["extensions", "check", str(_HELLO_PAGE)])

    assert result.exit_code == 0, result.output
    assert "ok omnigent.hello-page 0.1.0: browser bundle ok (" in result.output


def test_extensions_check_reports_manifest_project_mismatch(forget_modules, tmp_path) -> None:
    forget_modules("acme_check_mismatch")
    project = _write_extension_project(
        tmp_path,
        "acme_check_mismatch",
        _manifest_source() + "\ndef newer():\n    return get_manifest('2.0.0')\n",
        {"check": "acme_check_mismatch.plugin:newer"},
    )

    result = CliRunner().invoke(cli, ["extensions", "check", str(project)])

    assert result.exit_code == 1
    assert "rejected check = acme_check_mismatch.plugin:newer" in result.output
    assert "manifest version does not match pyproject.toml" in result.output
    assert "1 of 1 extension entry point(s) failed" in result.output


@pytest.mark.parametrize(
    ("package", "target"),
    [
        ("acme_check_dotted", "acme_check_dotted.plugin:Holder.get_manifest"),
        ("acme_check_extras", "acme_check_extras.plugin:get_manifest [extra]"),
    ],
)
def test_check_extension_project_loads_targets_as_the_server_does(
    forget_modules, tmp_path, package: str, target: str
) -> None:
    forget_modules(package)
    project = _write_extension_project(
        tmp_path,
        package,
        _manifest_source() + "\nclass Holder:\n    get_manifest = staticmethod(get_manifest)\n",
        {"check": target},
    )

    [result] = check_extension_project(project)

    assert result.error is None
    assert result.manifest is not None and result.manifest.id == "acme.check"


def test_extensions_check_rejects_exiting_factory_and_checks_the_rest(
    forget_modules, tmp_path
) -> None:
    forget_modules("acme_check_exit")
    project = _write_extension_project(
        tmp_path,
        "acme_check_exit",
        _manifest_source() + "\ndef leave():\n    raise SystemExit(0)\n",
        {"leaves": "acme_check_exit.plugin:leave", "works": "acme_check_exit.plugin:get_manifest"},
    )

    result = CliRunner().invoke(cli, ["extensions", "check", str(project)])

    assert result.exit_code == 1
    assert "rejected leaves = acme_check_exit.plugin:leave: exited with status 0" in result.output
    assert "ok acme.check 1.0.0" in result.output
    assert "1 of 2 extension entry point(s) failed" in result.output


def test_extensions_check_rejects_browser_bundle_in_namespace_package(
    forget_modules, tmp_path
) -> None:
    forget_modules("acme_check_namespace")
    project = _write_extension_project(
        tmp_path,
        "acme_check_namespace",
        _manifest_source(browser=True),
        {"check": "acme_check_namespace.plugin:get_manifest"},
    )
    package_dir = project / "src" / "acme_check_namespace"
    (package_dir / "__init__.py").unlink()
    (package_dir / "dist").mkdir()
    (package_dir / "dist" / "extension.js").write_text("// bundle\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["extensions", "check", str(project)])

    assert result.exit_code == 1
    assert "extension asset root must be a regular package" in result.output


def test_extensions_check_requires_declared_entry_points(tmp_path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "plain"\n', encoding="utf-8")

    result = CliRunner().invoke(cli, ["extensions", "check", str(tmp_path)])

    assert result.exit_code == 1
    assert "declares no 'omnigent.extensions' entry points" in result.output


def test_check_extension_project_imports_a_flat_layout(forget_modules, tmp_path) -> None:
    forget_modules("acme_check_flat")
    project = _write_extension_project(
        tmp_path,
        "acme_check_flat",
        _manifest_source(),
        {"check": "acme_check_flat.plugin:get_manifest"},
        flat=True,
    )

    [result] = check_extension_project(project)

    assert result.error is None
    assert result.manifest is not None and result.manifest.id == "acme.check"


def test_check_extension_project_rejects_a_module_imported_from_elsewhere(
    forget_modules, monkeypatch, tmp_path
) -> None:
    forget_modules("acme_check_collide")
    counting_factory = (
        "\nCALLS = []\n_build = get_manifest\n\n"
        "def get_manifest(version='1.0.0'):\n"
        "    CALLS.append(version)\n"
        "    return _build(version)\n"
    )
    other = _write_extension_project(
        tmp_path / "other", "acme_check_collide", _manifest_source() + counting_factory, {}
    )
    monkeypatch.syspath_prepend(str(other / "src"))
    foreign = importlib.import_module("acme_check_collide.plugin")
    project = _write_extension_project(
        tmp_path / "project",
        "acme_check_collide",
        _manifest_source(),
        {"check": "acme_check_collide.plugin:get_manifest"},
    )

    [result] = check_extension_project(project)

    assert result.error is not None
    assert "acme_check_collide.plugin was already imported from" in result.error
    assert str(other.resolve()) in result.error
    assert foreign.CALLS == []


@pytest.mark.parametrize(
    ("pyproject", "key"),
    [
        ('project = "x"\n', "`project`"),
        ('[project]\nname = "x"\nentry-points = "x"\n', "`project.entry-points`"),
        (
            '[project]\nname = "x"\n\n[project.entry-points]\n"omnigent.extensions" = "x"\n',
            "`project.entry-points.omnigent.extensions`",
        ),
    ],
)
def test_check_extension_project_rejects_non_table_metadata(
    tmp_path, pyproject: str, key: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")

    with pytest.raises(ExtensionAssetError, match=f"{key} in pyproject.toml must be a table"):
        check_extension_project(tmp_path)
