from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.extensions import (
    EXTENSION_API_VERSION,
    ExtensionEntrypoints,
    ExtensionManifest,
    ExtensionPluginState,
)
from omnigent.extensions.assets import ResolvedBundle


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


def _write_extension_project(root: Path, *, manifest_version: str) -> Path:
    """A minimal src-layout extension project whose manifest reports ``manifest_version``."""
    package = root / "src" / "acme_check_ext"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "plugin.py").write_text(
        "from omnigent.extensions import EXTENSION_API_VERSION, ExtensionManifest\n\n"
        "def get_manifest():\n"
        "    return ExtensionManifest(\n"
        '        id="acme.check", display_name="Check", distribution="acme-check-ext",\n'
        f'        version="{manifest_version}", requires_omnigent=">=0.11,<1",\n'
        "        extension_api=EXTENSION_API_VERSION,\n"
        "    )\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "acme-check-ext"\nversion = "1.0.0"\n\n'
        '[project.entry-points."omnigent.extensions"]\n'
        'check = "acme_check_ext.plugin:get_manifest"\n',
        encoding="utf-8",
    )
    return root


def test_extensions_check_accepts_reference_extension_source_tree() -> None:
    result = CliRunner().invoke(cli, ["extensions", "check", str(_HELLO_PAGE)])

    assert result.exit_code == 0, result.output
    assert "ok omnigent.hello-page 0.1.0: browser bundle ok (" in result.output


def test_extensions_check_reports_manifest_project_mismatch(monkeypatch, tmp_path) -> None:
    project = _write_extension_project(tmp_path, manifest_version="2.0.0")
    monkeypatch.delitem(sys.modules, "acme_check_ext", raising=False)
    monkeypatch.delitem(sys.modules, "acme_check_ext.plugin", raising=False)

    result = CliRunner().invoke(cli, ["extensions", "check", str(project)])

    assert result.exit_code == 1
    assert "rejected check = acme_check_ext.plugin:get_manifest" in result.output
    assert "manifest version does not match pyproject.toml" in result.output
    assert "1 of 1 extension entry point(s) failed" in result.output


def test_extensions_check_requires_declared_entry_points(tmp_path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "plain"\n', encoding="utf-8")

    result = CliRunner().invoke(cli, ["extensions", "check", str(tmp_path)])

    assert result.exit_code == 1
    assert "declares no 'omnigent.extensions' entry points" in result.output


def test_extensions_skill_prints_agent_skill() -> None:
    result = CliRunner().invoke(cli, ["extensions", "skill"])

    assert result.exit_code == 0
    assert result.output.startswith("---\nname: omnigent-extension\n")
    assert "omni extensions check" in result.output
