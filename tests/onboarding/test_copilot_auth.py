"""Tests for ``omnigent/onboarding/copilot_auth.py`` — the Copilot token store.

Copilot's GitHub token lives in a dedicated top-level ``copilot:`` config block
(not the shared global ``auth:``) and the omnigent secret store, resolved with
the same ``resolve_secret`` resolver the provider families use. These tests
isolate the config + secret store to a tmp dir (file backend, no OS keychain)
and assert the read/resolve/configured helpers behave — including the **soft**
resolution that returns ``None`` on a dangling reference instead of raising, so
a run / setup readout falls back rather than crashing. Mirrors
``test_cursor_auth.py``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from omnigent.errors import OmnigentError
from omnigent.onboarding import copilot_auth, extra_install
from omnigent.onboarding import secrets as secret_store
from omnigent.onboarding.copilot_auth import (
    COPILOT_SECRET_NAME,
    copilot_databricks_default_provider,
    copilot_github_token_configured,
    copilot_github_token_ref,
    copilot_github_token_settings,
    copilot_install_command,
    copilot_sdk_install_issue,
    copilot_sdk_installed,
    install_copilot_sdk,
    looks_like_github_copilot_token,
    resolve_copilot_github_token,
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolate config + secrets to tmp with the file secret backend.

    :returns: The tmp config-home dir, so a test can write a ``config.yaml``.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _write_config(tmp_path: Path, block: dict[str, object]) -> None:
    """Write *block* as the isolated ``config.yaml``."""
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(block))


# ---------------------------------------------------------------------------
# Token-shape check
# ---------------------------------------------------------------------------


def test_looks_like_github_copilot_token_accepts_pat_and_oauth() -> None:
    assert looks_like_github_copilot_token("github_pat_ABC123")
    assert looks_like_github_copilot_token("gho_ABC123")
    assert looks_like_github_copilot_token("ghu_ABC123")
    assert looks_like_github_copilot_token("ghs_ABC123")


def test_looks_like_github_copilot_token_rejects_classic_pat_and_junk() -> None:
    # Classic ``ghp_`` PATs are not accepted by Copilot.
    assert not looks_like_github_copilot_token("ghp_ABC123")
    assert not looks_like_github_copilot_token("")
    assert not looks_like_github_copilot_token("sk-not-a-github-token")


# ---------------------------------------------------------------------------
# ref / resolve / configured
# ---------------------------------------------------------------------------


def test_ref_and_resolve_none_when_no_block(tmp_path: Path) -> None:
    assert copilot_github_token_ref() is None
    assert resolve_copilot_github_token() is None
    assert copilot_github_token_configured() is False


def test_ref_prefers_token_ref_over_inline(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        {"copilot": {"github_token_ref": "env:GH_TOKEN", "github_token": "literal"}},
    )
    assert copilot_github_token_ref() == "env:GH_TOKEN"


def test_resolve_from_env_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, {"copilot": {"github_token_ref": "env:GH_TOKEN"}})
    monkeypatch.setenv("GH_TOKEN", "gho_resolved")
    assert resolve_copilot_github_token() == "gho_resolved"
    assert copilot_github_token_configured() is True


def test_resolve_from_keychain_reference(tmp_path: Path) -> None:
    secret_store.store_secret(COPILOT_SECRET_NAME, "gho_stored")
    _write_config(tmp_path, {"copilot": {"github_token_ref": f"keychain:{COPILOT_SECRET_NAME}"}})
    assert resolve_copilot_github_token() == "gho_stored"
    assert copilot_github_token_configured() is True


def test_dangling_reference_is_soft_none(tmp_path: Path) -> None:
    # An ``env:`` ref to an unset var resolves to None (never raises) and reads
    # as not-configured, so a run / readout falls back instead of crashing.
    _write_config(tmp_path, {"copilot": {"github_token_ref": "env:GH_TOKEN_MISSING"}})
    assert resolve_copilot_github_token() is None
    assert copilot_github_token_configured() is False


def test_resolve_from_inline_github_token_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A hand-edited config with only the inline ``github_token`` (no
    # ``github_token_ref``) still resolves via the right-hand ``or`` fallback.
    _write_config(tmp_path, {"copilot": {"github_token": "env:GH_TOKEN"}})
    monkeypatch.setenv("GH_TOKEN", "gho_inline")
    assert copilot_github_token_ref() == "env:GH_TOKEN"
    assert resolve_copilot_github_token() == "gho_inline"
    assert copilot_github_token_configured() is True


def test_dangling_keychain_reference_is_soft_none(tmp_path: Path) -> None:
    # A keychain ref to a name that was never stored resolves to None (never
    # raises) and reads as not-configured — the realistic "deleted keychain
    # entry" case, distinct from the env-var dangling case above.
    _write_config(tmp_path, {"copilot": {"github_token_ref": "keychain:copilot-never-stored"}})
    assert resolve_copilot_github_token() is None
    assert copilot_github_token_configured() is False


def test_settings_shape(tmp_path: Path) -> None:
    assert copilot_github_token_settings("keychain:copilot") == {
        "copilot": {"github_token_ref": "keychain:copilot"}
    }


# ---------------------------------------------------------------------------
# GitHub Enterprise host + gh-CLI login fallback
# ---------------------------------------------------------------------------


def test_github_host_none_when_unset(tmp_path: Path) -> None:
    assert copilot_auth.copilot_github_host() is None
    _write_config(tmp_path, {"copilot": {"github_token_ref": "keychain:copilot"}})
    assert copilot_auth.copilot_github_host() is None


@pytest.mark.parametrize(
    "stored",
    ["acme.ghe.com", "https://acme.ghe.com", "http://acme.ghe.com/", "  acme.ghe.com  "],
)
def test_github_host_normalized_to_bare_hostname(tmp_path: Path, stored: str) -> None:
    """A pasted URL is reduced to the bare hostname the Copilot CLI expects."""
    _write_config(tmp_path, {"copilot": {"github_host": stored}})
    assert copilot_auth.copilot_github_host() == "acme.ghe.com"


def test_host_and_token_settings_preserve_each_other(tmp_path: Path) -> None:
    """Each saver replaces the whole ``copilot:`` block, so neither may drop the other."""
    _write_config(tmp_path, {"copilot": {"github_token_ref": "keychain:copilot"}})
    assert copilot_auth.copilot_github_host_settings("acme.ghe.com") == {
        "copilot": {"github_token_ref": "keychain:copilot", "github_host": "acme.ghe.com"}
    }

    _write_config(tmp_path, {"copilot": {"github_host": "acme.ghe.com"}})
    assert copilot_github_token_settings("env:GH_TOKEN") == {
        "copilot": {"github_token_ref": "env:GH_TOKEN", "github_host": "acme.ghe.com"}
    }


def test_host_settings_clears_field_when_none(tmp_path: Path) -> None:
    _write_config(
        tmp_path, {"copilot": {"github_token_ref": "keychain:copilot", "github_host": "a.ghe.com"}}
    )
    assert copilot_auth.copilot_github_host_settings(None) == {
        "copilot": {"github_token_ref": "keychain:copilot"}
    }


def test_token_removal_keeps_configured_host(tmp_path: Path) -> None:
    """Removing the token must not take a configured GHE host with it."""
    _write_config(
        tmp_path, {"copilot": {"github_token_ref": "keychain:copilot", "github_host": "a.ghe.com"}}
    )
    assert copilot_auth.copilot_token_removal_settings() == {
        "copilot": {"github_host": "a.ghe.com"}
    }


def test_token_removal_none_when_no_host(tmp_path: Path) -> None:
    """With no host to keep, the caller unsets the whole block."""
    _write_config(tmp_path, {"copilot": {"github_token_ref": "keychain:copilot"}})
    assert copilot_auth.copilot_token_removal_settings() is None


def test_gh_cli_github_token_returns_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``gh auth login`` session is a usable Copilot credential."""
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="gho_abc\n", stderr="")

    monkeypatch.setattr(copilot_auth.subprocess, "run", _fake_run)
    assert copilot_auth.gh_cli_github_token() == "gho_abc"
    assert calls == [["gh", "auth", "token"]]

    calls.clear()
    assert copilot_auth.gh_cli_github_token("acme.ghe.com") == "gho_abc"
    assert calls == [["gh", "auth", "token", "--hostname", "acme.ghe.com"]]


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="not logged in"),
        subprocess.CompletedProcess(["gh"], 0, stdout="   \n", stderr=""),
        FileNotFoundError("gh"),
        subprocess.TimeoutExpired("gh", 10),
    ],
)
def test_gh_cli_github_token_soft_none(monkeypatch: pytest.MonkeyPatch, outcome: object) -> None:
    """Logged out, gh absent, or hung — never raise into a run or setup readout."""

    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[return-value]

    monkeypatch.setattr(copilot_auth.subprocess, "run", _fake_run)
    assert copilot_auth.gh_cli_github_token() is None


# ---------------------------------------------------------------------------
# Optional-SDK extra (parity with cursor / antigravity)
# ---------------------------------------------------------------------------


def test_copilot_extra_install_command_targets_extra() -> None:
    """The install command targets the optional ``copilot`` extra."""
    cmd = copilot_install_command()
    assert "omnigent[copilot]" in cmd
    assert "install" in cmd


def _set_sdk_version(
    monkeypatch: pytest.MonkeyPatch, sdk_version: str | None, legacy_version: str | None = None
) -> None:
    """Stub installed SDK 2 and legacy SDK versions (``None`` = absent)."""
    versions = {"microsoft-copilot-sdk": sdk_version, "github-copilot-sdk": legacy_version}

    def _version(name: str) -> str:
        if versions[name] is None:
            raise copilot_auth.importlib.metadata.PackageNotFoundError(name)
        return versions[name]

    monkeypatch.setattr(copilot_auth.importlib.metadata, "version", _version)


@pytest.mark.parametrize(
    ("sdk_version", "legacy_version", "expected"),
    [
        ("2.0.0", None, True),
        ("2.3.1", None, True),
        ("2.0.0", "1.0.0", False),
        (None, "1.0.0", False),
        ("1.0.0", None, False),
        ("3.0.0", None, False),
        (None, None, False),
    ],
)
def test_copilot_sdk_installed_requires_sdk2_distribution(
    monkeypatch: pytest.MonkeyPatch,
    sdk_version: str | None,
    legacy_version: str | None,
    expected: bool,
) -> None:
    """Only a clean ``microsoft-copilot-sdk`` 2.x install counts, even when ``copilot`` imports."""
    _set_sdk_version(monkeypatch, sdk_version, legacy_version)
    monkeypatch.setattr(copilot_auth.importlib.util, "find_spec", lambda name: object())
    assert copilot_sdk_installed() is expected


@pytest.mark.parametrize(
    ("sdk_version", "legacy_version", "expected_fragment"),
    [
        ("2.0.15", None, None),
        (None, None, None),
        (
            "2.0.15",
            "1.0.0",
            "Both legacy 'github-copilot-sdk' (1.0.0) and 'microsoft-copilot-sdk'",
        ),
        (None, "1.0.0", "Legacy 'github-copilot-sdk' (1.0.0) is installed"),
        ("1.0.0", None, "Installed 'microsoft-copilot-sdk' (1.0.0) is unsupported"),
        ("3.0.0", None, "Installed 'microsoft-copilot-sdk' (3.0.0) is unsupported"),
    ],
)
def test_copilot_sdk_install_issue_reports_mixed_and_legacy_installs(
    monkeypatch: pytest.MonkeyPatch,
    sdk_version: str | None,
    legacy_version: str | None,
    expected_fragment: str | None,
) -> None:
    """Mixed and legacy installs return an actionable diagnostic message."""
    _set_sdk_version(monkeypatch, sdk_version, legacy_version)
    issue = copilot_sdk_install_issue()
    if expected_fragment is None:
        assert issue is None
    else:
        assert issue is not None and expected_fragment in issue


def test_copilot_sdk_installed_false_when_spec_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Detection returns False when SDK 2 metadata exists but ``copilot`` is unimportable."""
    _set_sdk_version(monkeypatch, "2.0.0")
    monkeypatch.setattr(copilot_auth.importlib.util, "find_spec", lambda name: None)
    assert copilot_sdk_installed() is False


def test_copilot_sdk_installed_false_when_module_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``ModuleNotFoundError`` from ``find_spec`` reads as not-installed.

    ``find_spec`` can raise (not return ``None``) when a parent package is
    absent; the guard must swallow that rather than crash setup.
    """

    def _raise(name: str) -> object:
        raise ModuleNotFoundError("No module named 'copilot'")

    _set_sdk_version(monkeypatch, "2.0.0")
    monkeypatch.setattr(copilot_auth.importlib.util, "find_spec", _raise)
    assert copilot_sdk_installed() is False


def test_copilot_install_command_prefers_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    """With ``uv`` on PATH, the install runs ``uv pip install`` — no index URL."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(extra_install.sys, "executable", "/opt/venv/bin/python")
    cmd = copilot_install_command()
    assert cmd == [
        "uv",
        "pip",
        "install",
        "--python",
        "/opt/venv/bin/python",
        "omnigent[copilot]",
    ]
    assert not any("index" in part or "://" in part for part in cmd)


def test_copilot_install_command_falls_back_to_pip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``uv``, it falls back to this interpreter's pip — still no index."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: None)
    cmd = copilot_install_command()
    assert cmd == [
        extra_install.sys.executable,
        "-P",
        "-m",
        "pip",
        "install",
        "omnigent[copilot]",
    ]
    assert not any("index" in part or "://" in part for part in cmd)


def test_copilot_install_command_uv_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a ``uv tool`` venv, the install reinstalls the tool with the extra."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: True)
    monkeypatch.setattr(extra_install, "_installed_vcs_url", lambda: None)
    monkeypatch.setattr(extra_install, "_recorded_uv_tool_extras", list)
    cmd = copilot_install_command()
    assert cmd == ["uv", "tool", "install", "--force", "omnigent[copilot]"]


def test_install_copilot_sdk_runs_command_then_rechecks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shells the install argv, re-checks SDK 2, and pre-downloads the runtime."""
    import subprocess

    calls: list[list[str]] = []
    state = {"installed": False}

    def _run(argv: list[str], *, check: bool = False, timeout: float | None = None):
        calls.append(argv)
        if "install" in argv:
            state["installed"] = True
        return subprocess.CompletedProcess(args=argv, returncode=0)

    _set_sdk_version(monkeypatch, None, None)
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(copilot_auth.subprocess, "run", _run)
    monkeypatch.setattr(copilot_auth, "copilot_sdk_installed", lambda: state["installed"])

    assert install_copilot_sdk() is True
    assert calls == [
        [extra_install.sys.executable, "-P", "-m", "pip", "install", "omnigent[copilot]"],
        [copilot_auth.sys.executable, "-m", "copilot", "download-runtime"],
    ]


def test_install_copilot_sdk_uninstalls_legacy_first_and_downloads_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy ``github-copilot-sdk`` is uninstalled before installing SDK 2 and runtime."""
    import subprocess

    calls: list[list[str]] = []
    state = {"installed": False}

    def _run(argv: list[str], *, check: bool = False, timeout: float | None = None):
        calls.append(argv)
        if "install" in argv:
            state["installed"] = True
        return subprocess.CompletedProcess(args=argv, returncode=0)

    _set_sdk_version(monkeypatch, "2.0.15", "1.0.0")
    monkeypatch.setattr(copilot_auth, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(copilot_auth.shutil, "which", lambda name: None)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(copilot_auth.subprocess, "run", _run)
    monkeypatch.setattr(copilot_auth, "copilot_sdk_installed", lambda: state["installed"])

    assert install_copilot_sdk() is True
    assert calls == [
        [
            copilot_auth.sys.executable,
            "-P",
            "-m",
            "pip",
            "uninstall",
            "-y",
            "github-copilot-sdk",
        ],
        [
            extra_install.sys.executable,
            "-P",
            "-m",
            "pip",
            "install",
            "--force-reinstall",
            "omnigent[copilot]",
        ],
        [copilot_auth.sys.executable, "-m", "copilot", "download-runtime"],
    ]


def test_install_copilot_sdk_uv_reinstalls_package_after_legacy_uninstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When uv uninstalls legacy ``github-copilot-sdk``, reinstall ``microsoft-copilot-sdk``."""
    import subprocess

    calls: list[list[str]] = []
    state = {"installed": False}

    def _run(argv: list[str], *, check: bool = False, timeout: float | None = None):
        calls.append(argv)
        if "install" in argv:
            state["installed"] = True
        return subprocess.CompletedProcess(args=argv, returncode=0)

    _set_sdk_version(monkeypatch, "2.0.15", "1.0.0")
    monkeypatch.setattr(copilot_auth, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(copilot_auth.shutil, "which", lambda name: "/usr/local/bin/uv")
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: "/usr/local/bin/uv")
    monkeypatch.setattr(copilot_auth.subprocess, "run", _run)
    monkeypatch.setattr(copilot_auth, "copilot_sdk_installed", lambda: state["installed"])

    assert install_copilot_sdk() is True
    assert calls == [
        [
            "uv",
            "pip",
            "uninstall",
            "--python",
            copilot_auth.sys.executable,
            "github-copilot-sdk",
        ],
        [
            "uv",
            "pip",
            "install",
            "--reinstall-package",
            "microsoft-copilot-sdk",
            "--python",
            extra_install.sys.executable,
            "omnigent[copilot]",
        ],
        [copilot_auth.sys.executable, "-m", "copilot", "download-runtime"],
    ]


def test_install_copilot_sdk_reports_runtime_download_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed runtime download surfaces an error and returns False."""
    import subprocess

    def _run(argv: list[str], *, check: bool = False, timeout: float | None = None):
        rc = 1 if "download-runtime" in argv else 0
        return subprocess.CompletedProcess(args=argv, returncode=rc)

    _set_sdk_version(monkeypatch, None, None)
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(copilot_auth.subprocess, "run", _run)
    monkeypatch.setattr(copilot_auth, "copilot_sdk_installed", lambda: True)

    assert install_copilot_sdk() is False
    err = capsys.readouterr().err
    assert "download-runtime" in err
    assert "COPILOT_CLI_PATH" in err


def test_install_copilot_sdk_false_on_spawn_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A subprocess that can't spawn (OSError) is caught and reported as False."""

    def _boom(*args: object, **kwargs: object) -> object:
        raise OSError("no pip")

    _set_sdk_version(monkeypatch, None, None)
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(copilot_auth.subprocess, "run", _boom)
    assert install_copilot_sdk() is False


@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_databricks_default_provider_found_for_either_family(family: str) -> None:
    config = {"providers": {"dbx": {"kind": "databricks", "profile": "ws", "default": family}}}
    entry = copilot_databricks_default_provider(config)
    assert entry is not None and entry.name == "dbx" and entry.profile == "ws"


def test_non_databricks_default_provider_is_ignored() -> None:
    config = {
        "providers": {
            "router": {
                "kind": "key",
                "default": True,
                "openai": {"api_key": "env:ROUTER_KEY", "base_url": "https://example.com"},
            }
        }
    }
    assert copilot_databricks_default_provider(config) is None


def test_global_databricks_auth_is_a_default_provider() -> None:
    entry = copilot_databricks_default_provider({"auth": {"type": "databricks", "profile": "ws"}})
    assert entry is not None and entry.profile == "ws"


def test_no_databricks_configuration_returns_none(tmp_path: Path) -> None:
    _write_config(tmp_path, {"copilot": {"github_host": "acme.ghe.com"}})
    assert copilot_databricks_default_provider() is None


def test_backend_selection_reads_provider_and_ignores_unknown_values(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        {
            "providers": {"dbx": {"kind": "databricks", "profile": "ws"}},
            "copilot": {"backend": "databricks", "databricks_provider": "dbx"},
        },
    )
    assert copilot_auth.copilot_backend() == "databricks"
    selected = copilot_auth.copilot_selected_databricks_provider()
    assert selected is not None and selected.profile == "ws"
    # The Copilot-specific selection also feeds the default-provider lookup.
    assert copilot_databricks_default_provider() is not None
    _write_config(tmp_path, {"copilot": {"backend": "bogus"}})
    assert copilot_auth.copilot_backend() is None


def test_github_backend_opts_out_of_databricks_default() -> None:
    config = {
        "providers": {"dbx": {"kind": "databricks", "profile": "ws", "default": "anthropic"}},
        "copilot": {"backend": "github"},
    }
    assert copilot_databricks_default_provider(config) is None


def test_backend_choice_survives_token_host_and_removal_edits(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        {
            "copilot": {
                "backend": "databricks",
                "databricks_provider": "dbx",
                "github_host": "acme.ghe.com",
                "github_token_ref": "env:GH_TOKEN",
            }
        },
    )
    keep = {"backend": "databricks", "databricks_provider": "dbx"}
    assert copilot_github_token_settings("keychain:copilot")["copilot"] == {
        "github_token_ref": "keychain:copilot",
        "github_host": "acme.ghe.com",
        **keep,
    }
    assert copilot_auth.copilot_github_host_settings(None)["copilot"] == {
        "github_token_ref": "env:GH_TOKEN",
        **keep,
    }
    assert copilot_auth.copilot_token_removal_settings() == {
        "copilot": {"github_host": "acme.ghe.com", **keep}
    }


def test_backend_settings_preserve_token_and_host(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        {"copilot": {"github_host": "acme.ghe.com", "github_token_ref": "env:GH_TOKEN"}},
    )
    assert copilot_auth.copilot_backend_settings("databricks", "dbx")["copilot"] == {
        "github_host": "acme.ghe.com",
        "github_token_ref": "env:GH_TOKEN",
        "backend": "databricks",
        "databricks_provider": "dbx",
    }
    assert copilot_auth.copilot_backend_settings(None)["copilot"] == {
        "github_host": "acme.ghe.com",
        "github_token_ref": "env:GH_TOKEN",
    }


_ROUTER = {
    "kind": "gateway",
    "openai": {"base_url": "https://llm.example.com/v1", "api_key_ref": "env:ROUTER_KEY"},
}


def test_selected_provider_returns_named_compatible_provider(tmp_path: Path) -> None:
    config = {"providers": {"router": _ROUTER}, "copilot": {"provider": "router"}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    # A stray provider name selects nothing until the provider backend is chosen.
    assert copilot_auth.copilot_selected_provider() is None
    config["copilot"]["backend"] = "provider"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    assert copilot_auth.copilot_backend() == copilot_auth.COPILOT_BACKEND_PROVIDER
    entry = copilot_auth.copilot_selected_provider()
    assert entry is not None and entry.name == "router"
    # A provider backend opts out of the Databricks default.
    assert copilot_auth.copilot_databricks_provider_for_default_model() is None


@pytest.mark.parametrize(
    "providers",
    [
        {},
        {"router": {"kind": "databricks", "profile": "ws"}},
        {
            "router": {
                "kind": "key",
                "gemini": {"base_url": "https://llm.example.com", "api_key_ref": "env:ROUTER_KEY"},
            }
        },
    ],
    ids=["missing", "databricks-kind", "no-anthropic-or-openai-family"],
)
def test_selected_provider_rejects_unusable_provider(
    tmp_path: Path, providers: dict[str, object]
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {"providers": providers, "copilot": {"backend": "provider", "provider": "router"}}
        )
    )
    with pytest.raises(OmnigentError, match=r"copilot\.provider"):
        copilot_auth.copilot_selected_provider()


def test_provider_choice_survives_token_edits(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"copilot": {"backend": "provider", "provider": "router"}})
    )
    block = copilot_auth.copilot_github_token_settings("env:GH_TOKEN")["copilot"]
    assert block == {
        "github_token_ref": "env:GH_TOKEN",
        "backend": "provider",
        "provider": "router",
    }
