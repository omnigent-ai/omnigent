"""Tests for the per-host harness version report and the update decision."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from omnigent.harness_install_spec import (
    NPM_REGISTRY,
    PYPI_PROJECT,
    HarnessInstallSpec,
    HarnessVersionSource,
    LatestVersionSource,
)
from omnigent.harness_versions import LatestVersionClient
from omnigent.onboarding import harness_report, harness_update
from omnigent.onboarding.harness_install import HarnessInstallResult


class _LatestFake:
    """Answers latest-version lookups with canned versions keyed by package name."""

    def __init__(self, versions: dict[str, str]) -> None:
        self._versions = versions
        self.sources: list[LatestVersionSource] = []

    def __call__(self, source: LatestVersionSource, timeout_s: float) -> str:
        self.sources.append(source)
        if source.name in self._versions:
            return self._versions[source.name]
        raise OSError("no canned version for this package")


def _client(versions: dict[str, str] | None = None) -> LatestVersionClient:
    return LatestVersionClient(fetch_version=_LatestFake(versions or {}))


@dataclass
class _Host:
    """Installed versions per install key; ``None`` means the binary is absent."""

    versions: dict[str, str | None] = field(default_factory=dict)

    def probe(self, key: str) -> tuple[bool, str | None]:
        version = self.versions.get(key)
        return version is not None, version


def _specs(*, codex_updatable: bool = True) -> dict[str, HarnessInstallSpec]:
    """Claude and Codex are UI-updatable core specs; Cursor is installer-only."""
    return {
        "anthropic": HarnessInstallSpec(
            "Claude", "claude", None, min_version="2.1.161", ui_updatable=True
        ),
        "openai": HarnessInstallSpec(
            "Codex", "codex", "@openai/codex", ui_updatable=codex_updatable
        ),
        "cursor": HarnessInstallSpec("Cursor", "cursor-agent", None),
    }


@pytest.fixture
def two_harness_host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    """A host with Claude too old, Codex behind, and Cursor missing."""
    host = _Host({"anthropic": "2.1.160", "openai": "0.160.0", "cursor": None})
    monkeypatch.setattr(harness_report, "_all_harness_install", _specs)
    monkeypatch.setattr(harness_report, "harness_cli_version_probe", host.probe)
    monkeypatch.setattr(harness_report, "harness_version_sources", dict)
    return host


def _rows_by_harness(client: LatestVersionClient, *, check_latest: bool = True) -> dict:
    return {
        row.harness: row
        for row in harness_report.build_harness_report(client, check_latest=check_latest)
    }


def test_report_classifies_each_harness_and_offers_updates_only_where_allowed(
    two_harness_host: _Host,
) -> None:
    rows = _rows_by_harness(_client({"@openai/codex": "0.170.0"}))

    claude = rows["claude"]
    assert claude.status == "too-old"
    assert claude.can_update is True
    assert claude.minimum_version == "2.1.161"

    codex = rows["codex"]
    assert codex.status == "update-available"
    assert codex.latest_version == "0.170.0"
    assert codex.latest_source == NPM_REGISTRY
    assert codex.can_update is True

    cursor = rows["cursor"]
    assert cursor.status == "missing"
    assert cursor.can_update is False


def test_report_never_offers_update_for_a_spec_that_is_not_ui_updatable(
    two_harness_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness_report, "_all_harness_install", lambda: _specs(codex_updatable=False)
    )
    rows = _rows_by_harness(_client({"@openai/codex": "0.170.0"}))
    assert rows["codex"].status == "update-available"
    assert rows["codex"].can_update is False


def test_report_includes_sdk_and_pip_extra_harnesses(
    two_harness_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness_report,
        "harness_version_sources",
        lambda: {
            "packaging-extra": HarnessVersionSource(
                display="Packaging extra",
                distribution="packaging",
                latest=LatestVersionSource(PYPI_PROJECT, "packaging"),
            ),
            "absent-extra": HarnessVersionSource(
                display="Absent extra", distribution="omnigent-not-installed-here"
            ),
        },
    )
    rows = _rows_by_harness(_client({"packaging": "999.0.0"}))
    extra = rows["packaging-extra"]
    assert extra.installed_version is not None
    assert extra.latest_version == "999.0.0"
    assert extra.status == "update-available"
    assert extra.can_update is False
    assert rows["absent-extra"].status == "missing"


def test_report_ignores_a_plugin_version_source_that_names_a_cli_row(
    two_harness_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # "codex" is the report id of the core openai row, so this source must not shadow it.
    monkeypatch.setattr(
        harness_report,
        "harness_version_sources",
        lambda: {"codex": HarnessVersionSource(display="Impostor", distribution="packaging")},
    )
    rows = harness_report.build_harness_report(_client(), check_latest=False)
    assert [row.display for row in rows].count("Impostor") == 0
    assert [row.harness for row in rows].count("codex") == 1


def test_report_does_no_registry_traffic_unless_the_latest_check_is_requested(
    two_harness_host: _Host,
) -> None:
    fake = _LatestFake({"@openai/codex": "0.170.0"})
    client = LatestVersionClient(fetch_version=fake)

    rows = _rows_by_harness(client, check_latest=False)

    assert fake.sources == []
    assert rows["codex"].latest_version is None
    assert rows["codex"].latest_error is None
    # The source is still declared, so the UI can say the version was not checked.
    assert rows["codex"].latest_source == NPM_REGISTRY
    assert rows["codex"].status == "ok"


def test_report_rows_are_sorted_by_display_name(two_harness_host: _Host) -> None:
    rows = harness_report.build_harness_report(_client())
    names = [row.display.casefold() for row in rows]
    assert names == sorted(names)


def test_report_keeps_installed_version_when_the_registry_is_unreachable(
    two_harness_host: _Host,
) -> None:
    rows = _rows_by_harness(_client())
    codex = rows["codex"]
    assert codex.status == "ok"
    assert codex.latest_version is None
    assert codex.latest_error == "OSError"


def test_default_report_returns_cached_latest_versions_without_any_lookup(
    two_harness_host: _Host,
) -> None:
    fake = _LatestFake({"@openai/codex": "0.170.0"})
    client = LatestVersionClient(fetch_version=fake)
    harness_report.build_harness_report(client, check_latest=True)
    lookups_after_check = len(fake.sources)

    rows = _rows_by_harness(client, check_latest=False)

    assert len(fake.sources) == lookups_after_check
    codex = rows["codex"]
    assert codex.latest_version == "0.170.0"
    assert codex.status == "update-available"
    assert codex.latest_checked_at is not None
    assert codex.latest_checked_at.endswith("+00:00")
    # A harness with no latest source has no check time to show.
    assert rows["claude"].latest_checked_at is None


class _InstallerFake:
    """Stands in for try_install_harness_cli; moves the host's version on success."""

    def __init__(self, host: _Host, key: str, result: HarnessInstallResult, after: str) -> None:
        self._host = host
        self._key = key
        self._result = result
        self._after = after
        self.previous_versions: list[str | None] = []

    def __call__(self, key: str, *, previous_version: str | None = None) -> HarnessInstallResult:
        self.previous_versions.append(previous_version)
        self._host.versions[self._key] = self._after
        return self._result


@pytest.fixture
def codex_host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    """A host with Codex installed at 0.160.0, which is update-eligible."""
    host = _Host({"openai": "0.160.0", "kimi": "1.0.0"})
    specs = {
        "openai": HarnessInstallSpec(
            "Codex", "codex", "@openai/codex", min_version="0.137.0", ui_updatable=True
        ),
        "kimi": HarnessInstallSpec("Kimi", "kimi", "omnigent-kimi-cli", ui_updatable=True),
        "cursor": HarnessInstallSpec("Cursor", "cursor-agent", None),
    }
    monkeypatch.setattr(harness_update, "_all_harness_install", lambda: specs)
    monkeypatch.setattr(harness_update, "harness_install_spec", specs.get)
    monkeypatch.setattr(harness_update, "harness_cli_version_probe", host.probe)
    return host


def _use_installer(
    monkeypatch: pytest.MonkeyPatch,
    host: _Host,
    key: str,
    result: HarnessInstallResult,
    after: str,
) -> _InstallerFake:
    fake = _InstallerFake(host, key, result, after)
    monkeypatch.setattr(harness_update, "try_install_harness_cli", fake)
    return fake


LATEST_CODEX = _client({"@openai/codex": "0.170.0"})


def test_update_refuses_while_sessions_run_unless_forced(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use_installer(
        monkeypatch, codex_host, "openai", HarnessInstallResult(True, None), "0.170.0"
    )
    busy = harness_update.update_harness_cli(
        "codex", force=False, running_sessions=2, client=LATEST_CODEX
    )
    assert busy.status == "busy"
    assert busy.running_sessions == 2
    assert fake.previous_versions == []

    forced = harness_update.update_harness_cli(
        "codex", force=True, running_sessions=2, client=LATEST_CODEX
    )
    assert forced.status == "ok"
    assert forced.version_after == "0.170.0"


def test_update_passes_the_pre_update_version_to_the_installer(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use_installer(
        monkeypatch, codex_host, "openai", HarnessInstallResult(True, None), "0.170.0"
    )
    outcome = harness_update.update_harness_cli(
        "codex", force=False, running_sessions=0, client=LATEST_CODEX
    )
    assert outcome.status == "ok"
    assert outcome.version_before == "0.160.0"
    assert fake.previous_versions == ["0.160.0"]


def test_update_fails_when_the_old_binary_remains(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "installer completed but 'codex' is still 0.160.0"
    _use_installer(
        monkeypatch, codex_host, "openai", HarnessInstallResult(False, reason), "0.160.0"
    )
    outcome = harness_update.update_harness_cli(
        "codex", force=False, running_sessions=0, client=LATEST_CODEX
    )
    assert outcome.status == "failed"
    assert outcome.version_after == "0.160.0"
    assert outcome.error == reason


def test_update_is_a_noop_when_already_current(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use_installer(
        monkeypatch, codex_host, "openai", HarnessInstallResult(True, None), "0.170.0"
    )
    codex_host.versions["openai"] = "0.170.0"
    outcome = harness_update.update_harness_cli(
        "codex", force=False, running_sessions=0, client=LATEST_CODEX
    )
    assert outcome.status == "noop"
    assert fake.previous_versions == []


def test_update_is_unsupported_for_a_harness_whose_spec_is_not_ui_updatable(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use_installer(
        monkeypatch, codex_host, "cursor", HarnessInstallResult(True, None), "1.0.0"
    )
    outcome = harness_update.update_harness_cli(
        "cursor", force=False, running_sessions=0, client=LATEST_CODEX
    )
    assert outcome.status == "unsupported"
    assert "cannot be updated from the UI" in (outcome.error or "")
    assert fake.previous_versions == []


def test_update_accepts_a_host_plugin_harness_the_server_does_not_know(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use_installer(
        monkeypatch, codex_host, "kimi", HarnessInstallResult(True, None), "1.1.0"
    )
    outcome = harness_update.update_harness_cli(
        "kimi", force=False, running_sessions=0, client=_client({"omnigent-kimi-cli": "1.1.0"})
    )
    assert outcome.status == "ok"
    assert outcome.version_after == "1.1.0"
    assert fake.previous_versions == ["1.0.0"]


def test_update_makes_no_lookup_when_update_checks_are_disabled(
    codex_host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_NO_UPDATE_CHECK", "1")
    fake = _use_installer(
        monkeypatch, codex_host, "openai", HarnessInstallResult(True, None), "0.170.0"
    )
    latest = _LatestFake({"@openai/codex": "0.170.0"})
    outcome = harness_update.update_harness_cli(
        "codex",
        force=False,
        running_sessions=0,
        client=LatestVersionClient(fetch_version=latest),
    )
    # Installed 0.160.0 is above the 0.137.0 floor and no latest is known, so nothing runs.
    assert outcome.status == "noop"
    assert latest.sources == []
    assert fake.previous_versions == []
