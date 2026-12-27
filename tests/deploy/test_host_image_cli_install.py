"""Regression tests for managed host image CLI availability."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "dockerfile",
    [
        _ROOT / "deploy/docker/Dockerfile",
        _ROOT / "deploy/docker/Dockerfile.ubi",
    ],
)
def test_host_images_install_pinned_kiro_cli(dockerfile: Path) -> None:
    """Managed host images must preinstall a *pinned* Kiro CLI binary.

    The public npm package named ``kiro-cli`` is unrelated and exposes no
    ``kiro-cli`` binary. Kiro's ``curl …/install`` script has no version flag
    (it always fetches ``latest``), so the images instead pull the immutable,
    versioned per-arch zip from the CDN, verify its sha256, and copy the binary
    onto the global PATH (see the pinning rationale in the Dockerfiles). This
    guards both that the pin stays in place and that the old unpinned installer
    never creeps back.
    """
    text = dockerfile.read_text()

    # Pinned to an explicit version, fetched from the immutable versioned CDN
    # path — not the unpinned ``cli.kiro.dev/install`` script, not ``…/latest/``.
    assert "ARG KIRO_CLI_VERSION=" in text
    assert "https://prod.download.cli.kiro.dev/stable/${KIRO_CLI_VERSION}/" in text
    assert "https://cli.kiro.dev/install" not in text
    # Integrity-checked, then copied onto the global PATH for all sandbox users.
    assert "sha256sum -c" in text
    assert "install -m 0755 /root/.local/bin/kiro-cli /usr/local/bin/kiro-cli" in text
    # kiro-cli is not an npm package, so it must not appear in the npm install list.
    assert "      kiro-cli \\" not in text


@pytest.mark.parametrize(
    "dockerfile",
    [
        _ROOT / "deploy/docker/Dockerfile",
        _ROOT / "deploy/docker/Dockerfile.ubi",
    ],
)
def test_host_images_include_kiro_installer_dependency(dockerfile: Path) -> None:
    """Kiro's installer needs ``unzip`` on Linux."""
    text = dockerfile.read_text()
    assert "unzip" in text


def test_extra_cli_rows_match_harness_install_table() -> None:
    """install-harness-cli.sh's npm + goose rows stay in sync with _HARNESS_INSTALL.

    The script resolves ``EXTRA_HARNESS_CLIS`` names to the same npm package
    and default pin the runtime installs via ``omnigent setup``, behind a
    "keep in sync" comment. A drift would bake a package or pin the runtime
    then rejects (opencode's runtime gate bounds 2.x), so assert the two
    tables agree instead of trusting the comment.
    """
    from omnigent.onboarding import harness_install as hi

    script = (_ROOT / "deploy/docker/install-harness-cli.sh").read_text()

    opencode = hi._HARNESS_INSTALL[hi.OPENCODE_KEY]
    assert opencode.package == "@opencode/cli@2.0.32"
    pkg, _, pin = opencode.package.rpartition("@")
    assert f"{pkg}@${{version:-{pin}}}" in script
    # v1 opencode-ai owns the same global `opencode` bin (npm EEXIST); this
    # script doesn't remove it, it checks and fails loudly instead.
    assert "npm rm -g opencode-ai >" not in script
    assert "npm ls -g opencode-ai" in script

    qwen = hi._HARNESS_INSTALL[hi.QWEN_KEY]
    assert qwen.package == "@qwen-code/qwen-code"
    assert f"{qwen.package}${{version:+@$version}}" in script

    # goose's default pin mirrors the runtime's minimum supported goose.
    assert f"${{1:-{hi._GOOSE_MIN_VERSION}}}" in script


_AGY_RELEASES = "https://github.com/google-antigravity/antigravity-cli/releases"


def _parse_dockerfile_agy_pins(text: str) -> tuple[str, str, str]:
    version = re.search(r"^ARG AGY_VERSION=(\S+)$", text, re.MULTILINE)
    amd64 = re.search(r"^ARG AGY_SHA256_AMD64=([0-9a-f]{64})$", text, re.MULTILINE)
    arm64 = re.search(r"^ARG AGY_SHA256_ARM64=([0-9a-f]{64})$", text, re.MULTILINE)
    assert version and amd64 and arm64
    return version.group(1), amd64.group(1), arm64.group(1)


@pytest.mark.parametrize("name", ["Dockerfile", "Dockerfile.ubi"])
def test_host_images_pin_agy_and_fail_on_extra_cli_errors(name: str) -> None:
    """Both images pin the same agy build and fail when an extra CLI install fails."""
    primary_pins = _parse_dockerfile_agy_pins((_ROOT / "deploy/docker/Dockerfile").read_text())
    text = (_ROOT / "deploy/docker" / name).read_text()

    assert _parse_dockerfile_agy_pins(text) == primary_pins
    # install-harness-cli.sh reads the pin from the environment.
    assert "ENV AGY_VERSION=${AGY_VERSION} \\\n" in text
    assert "AGY_SHA256_AMD64=${AGY_SHA256_AMD64} \\\n" in text
    assert "AGY_SHA256_ARM64=${AGY_SHA256_ARM64}\n" in text
    assert 'RUN set -eu; \\\n    if [ -n "${EXTRA_HARNESS_CLIS}" ]; then' in text


@pytest.mark.parametrize("name", ["Dockerfile", "install-harness-cli.sh"])
def test_agy_installs_verify_pinned_release_sha256(name: str) -> None:
    """The baked and opt-in agy installs fetch the pinned asset and check its sha256."""
    text = (_ROOT / "deploy/docker" / name).read_text()

    assert f"{_AGY_RELEASES}/download/${{AGY_VERSION}}/${{asset}}" in text
    assert f"{_AGY_RELEASES}/latest" not in text
    assert re.search(r'echo "\$\{sha\} +/tmp/agy\.tar\.gz" \| sha256sum -c -', text)


def test_ci_agy_matches_host_image_pin() -> None:
    """CI runs the harness tests against the agy release the host images ship."""
    version, _, _ = _parse_dockerfile_agy_pins((_ROOT / "deploy/docker/Dockerfile").read_text())
    manifest = json.loads((_ROOT / ".github/actions/setup-harness-cli/manifest.json").read_text())
    agy = manifest["agy"]

    assert agy["version"] == version
    assert (
        agy["platforms"]["Linux-X64"]["url"]
        == f"{_AGY_RELEASES}/download/{version}/agy_cli_linux_x64.tar.gz"
    )
