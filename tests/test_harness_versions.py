"""Unit tests for harness version classification and the latest-version client."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from omnigent import harness_versions
from omnigent.harness_install_spec import (
    GITHUB_RELEASE,
    NPM_REGISTRY,
    PYPI_PROJECT,
    HarnessInstallSpec,
    LatestVersionSource,
)
from omnigent.harness_versions import (
    STATUS_MISSING,
    STATUS_OK,
    STATUS_TOO_OLD,
    STATUS_UNKNOWN,
    STATUS_UPDATE_AVAILABLE,
    LatestVersionClient,
    cached_latest_versions_by_source,
    classify_harness_version,
    fetch_latest_version_for_source,
    latest_version_from_payload,
    latest_version_url,
    latest_versions_by_source,
    npm_registry_base,
    parse_version,
)


@pytest.fixture(autouse=True)
def _isolated_npm_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's npm env and ~/.npmrc out of registry resolution."""
    monkeypatch.delenv("NPM_CONFIG_REGISTRY", raising=False)
    monkeypatch.delenv("npm_config_registry", raising=False)
    monkeypatch.delenv("OMNIGENT_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(harness_versions.Path, "home", classmethod(lambda cls: tmp_path))


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"binary_present": False, "installed": None, "minimum": None, "latest": None},
            STATUS_MISSING,
        ),
        (
            {"binary_present": True, "installed": None, "minimum": None, "latest": "2.0.0"},
            STATUS_UNKNOWN,
        ),
        (
            {"binary_present": True, "installed": "1.0.0", "minimum": "2.0.0", "latest": "1.0.0"},
            STATUS_TOO_OLD,
        ),
        (
            {"binary_present": True, "installed": "1.0.0", "minimum": "0.1.0", "latest": "1.2.0"},
            STATUS_UPDATE_AVAILABLE,
        ),
        (
            {"binary_present": True, "installed": "1.2.0", "minimum": "0.1.0", "latest": "1.2.0"},
            STATUS_OK,
        ),
        # No latest source known: the installed version alone is reported as ok.
        (
            {"binary_present": True, "installed": "1.2.0", "minimum": None, "latest": None},
            STATUS_OK,
        ),
        # Too old outranks an available update: the minimum is the launch blocker.
        (
            {"binary_present": True, "installed": "1.0.0", "minimum": "2.0.0", "latest": "3.0.0"},
            STATUS_TOO_OLD,
        ),
    ],
)
def test_classify_harness_version_covers_each_status(kwargs, expected) -> None:
    assert classify_harness_version(**kwargs) == expected


def test_classify_handles_date_shaped_versions() -> None:
    status = classify_harness_version(
        binary_present=True,
        installed="2026.06.22",
        minimum="2026.06.02",
        latest="2026.07.01",
    )
    assert status == STATUS_UPDATE_AVAILABLE


def test_parse_version_falls_back_to_leading_semver() -> None:
    parsed = parse_version("0.146.0-alpha.9.2")
    assert parsed is not None
    assert str(parsed) == "0.146.0"
    assert parse_version("not a version") is None
    assert parse_version(None) is None


def test_npm_registry_base_prefers_the_environment_over_npmrc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".npmrc").write_text("registry=https://npm.example.test/\n", encoding="utf-8")
    assert npm_registry_base() == "https://npm.example.test"
    monkeypatch.setenv("npm_config_registry", "https://mirror.example.test/npm/")
    assert npm_registry_base() == "https://mirror.example.test/npm"


def test_npm_registry_base_defaults_to_npmjs_without_config() -> None:
    assert npm_registry_base() == "https://registry.npmjs.org"


def test_latest_version_url_per_registry_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("npm_config_registry", "https://registry.example.test")
    assert (
        latest_version_url(LatestVersionSource(NPM_REGISTRY, "@openai/codex"))
        == "https://registry.example.test/@openai%2Fcodex/latest"
    )
    assert (
        latest_version_url(LatestVersionSource(GITHUB_RELEASE, "owner/repo"))
        == "https://api.github.com/repos/owner/repo/releases/latest"
    )


def test_latest_version_url_rejects_malformed_github_name() -> None:
    with pytest.raises(ValueError, match="owner/repo"):
        latest_version_url(LatestVersionSource(GITHUB_RELEASE, "not-a-repo"))


def test_latest_version_url_rejects_a_non_http_npm_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("npm_config_registry", "file:///srv/registry")
    with pytest.raises(ValueError, match="http"):
        latest_version_url(LatestVersionSource(NPM_REGISTRY, "@openai/codex"))


@pytest.mark.parametrize(
    ("source", "payload", "expected"),
    [
        (LatestVersionSource(NPM_REGISTRY, "x"), {"version": "1.2.3"}, "1.2.3"),
        (LatestVersionSource(GITHUB_RELEASE, "o/r"), {"tag_name": "v7.8.9"}, "7.8.9"),
        (LatestVersionSource(NPM_REGISTRY, "x"), {"version": "garbage"}, None),
        (LatestVersionSource(NPM_REGISTRY, "x"), ["not", "a", "mapping"], None),
    ],
)
def test_latest_version_from_payload(source, payload, expected) -> None:
    assert latest_version_from_payload(source, payload) == expected


def test_pypi_latest_version_is_read_through_the_package_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, float]] = []

    def fake_index_latest(project: str, *, timeout: float) -> str | None:
        calls.append((project, timeout))
        return "4.5.6"

    monkeypatch.setattr(harness_versions, "index_latest_version", fake_index_latest)
    source = LatestVersionSource(PYPI_PROJECT, "omnigent-kimi")
    assert fetch_latest_version_for_source(source, 2.5) == "4.5.6"
    assert calls == [("omnigent-kimi", 2.5)]


def test_install_spec_derives_npm_source_only_when_unpinned() -> None:
    unpinned = HarnessInstallSpec("Codex", "codex", "@openai/codex")
    pinned = HarnessInstallSpec("OpenCode", "opencode", "@opencode/cli@2.0.32")
    installer_only = HarnessInstallSpec("Claude", "claude", None)
    assert unpinned.latest_source() == LatestVersionSource(NPM_REGISTRY, "@openai/codex")
    assert pinned.latest_source() is None
    assert installer_only.latest_source() is None


class _FakeLatestFetch:
    """Records lookups and returns canned versions, or raises canned errors."""

    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[LatestVersionSource, float]] = []

    def __call__(self, source: LatestVersionSource, timeout_s: float) -> str | None:
        self.calls.append((source, timeout_s))
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


NPM_CODEX = LatestVersionSource(NPM_REGISTRY, "@openai/codex")


def test_client_caches_a_successful_lookup_within_ttl() -> None:
    fetch = _FakeLatestFetch(["1.0.0"])
    clock = _Clock()
    client = LatestVersionClient(fetch_version=fetch, ttl_s=60.0, clock=clock)

    assert client.lookup(NPM_CODEX).version == "1.0.0"
    clock.now += 30.0
    assert client.lookup(NPM_CODEX).version == "1.0.0"
    assert len(fetch.calls) == 1
    assert fetch.calls[0][1] == client._timeout_s


def test_client_keeps_last_good_version_when_offline_and_backs_off() -> None:
    fetch = _FakeLatestFetch(["1.0.0", OSError("offline"), "1.1.0"])
    clock = _Clock()
    client = LatestVersionClient(
        fetch_version=fetch, ttl_s=60.0, retry_backoff_s=300.0, clock=clock
    )

    assert client.lookup(NPM_CODEX).version == "1.0.0"
    clock.now += 61.0
    offline = client.lookup(NPM_CODEX)
    assert offline.version == "1.0.0"
    assert offline.error == "OSError"
    # Still inside the backoff window: no new request.
    clock.now += 100.0
    assert client.lookup(NPM_CODEX).error == "OSError"
    assert len(fetch.calls) == 2
    # After the backoff the next lookup fetches again and recovers.
    clock.now += 300.0
    recovered = client.lookup(NPM_CODEX)
    assert recovered.version == "1.1.0"
    assert recovered.error is None


def test_client_reports_failure_without_a_prior_version() -> None:
    client = LatestVersionClient(fetch_version=_FakeLatestFetch([ValueError("bad json")]))
    lookup = client.lookup(NPM_CODEX)
    assert lookup.version is None
    assert lookup.error == "ValueError"


def test_client_treats_a_source_without_a_version_as_a_failure() -> None:
    client = LatestVersionClient(fetch_version=_FakeLatestFetch([None]), clock=_Clock())
    lookup = client.lookup(NPM_CODEX)
    assert lookup.version is None
    assert lookup.error == "ValueError"


def test_client_records_a_transport_error_by_class_name() -> None:
    import httpx

    client = LatestVersionClient(
        fetch_version=_FakeLatestFetch([httpx.ConnectError("refused")]), clock=_Clock()
    )
    assert client.lookup(NPM_CODEX).error == "ConnectError"


def test_client_does_not_fetch_when_update_checks_are_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_NO_UPDATE_CHECK", "1")
    fetch = _FakeLatestFetch(["1.0.0"])
    lookup = LatestVersionClient(fetch_version=fetch, clock=_Clock()).lookup(NPM_CODEX)
    assert lookup.version is None
    assert lookup.error is None
    assert fetch.calls == []


def test_client_cache_is_bounded() -> None:
    sources = [LatestVersionSource(NPM_REGISTRY, f"pkg-{index}") for index in range(4)]
    fetch = _FakeLatestFetch(["1.0.0"] * 4)
    client = LatestVersionClient(fetch_version=fetch, max_entries=2, clock=_Clock())
    for source in sources:
        client.lookup(source)
    assert len(client._entries) == 2


def test_latest_versions_by_source_skips_none_and_runs_each_once() -> None:
    fetch = _FakeLatestFetch(["2.0.0"])
    client = LatestVersionClient(fetch_version=fetch, clock=_Clock())
    results = latest_versions_by_source({"a": NPM_CODEX, "b": None}, client)
    assert results["a"] is not None and results["a"].version == "2.0.0"
    assert results["b"] is None
    assert len(fetch.calls) == 1


def test_lookup_records_the_wall_clock_time_of_the_registry_attempt() -> None:
    client = LatestVersionClient(fetch_version=_FakeLatestFetch(["1.0.0"]), clock=_Clock())
    before = time.time()
    lookup = client.lookup(NPM_CODEX)
    assert lookup.checked_at is not None
    assert before <= lookup.checked_at <= time.time()


def test_cached_returns_a_fresh_successful_lookup_without_fetching() -> None:
    fetch = _FakeLatestFetch(["1.0.0"])
    clock = _Clock()
    client = LatestVersionClient(fetch_version=fetch, ttl_s=3600.0, clock=clock)
    assert client.cached(NPM_CODEX) is None
    checked = client.lookup(NPM_CODEX)
    clock.now += 60.0
    cached = client.cached(NPM_CODEX)
    assert cached is not None
    assert cached.version == "1.0.0"
    assert cached.error is None
    assert cached.checked_at == checked.checked_at
    assert len(fetch.calls) == 1


def test_cached_ignores_an_expired_entry() -> None:
    clock = _Clock()
    client = LatestVersionClient(
        fetch_version=_FakeLatestFetch(["1.0.0"]), ttl_s=60.0, clock=clock
    )
    client.lookup(NPM_CODEX)
    clock.now += 61.0
    assert client.cached(NPM_CODEX) is None


def test_cached_ignores_a_failed_lookup() -> None:
    client = LatestVersionClient(
        fetch_version=_FakeLatestFetch([OSError("offline")]), clock=_Clock()
    )
    assert client.lookup(NPM_CODEX).error == "OSError"
    assert client.cached(NPM_CODEX) is None


def test_cached_is_empty_when_update_checks_are_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LatestVersionClient(fetch_version=_FakeLatestFetch(["1.0.0"]), clock=_Clock())
    client.lookup(NPM_CODEX)
    monkeypatch.setenv("OMNIGENT_NO_UPDATE_CHECK", "1")
    assert client.cached(NPM_CODEX) is None


def test_cached_latest_versions_by_source_reads_the_cache_and_skips_none() -> None:
    fetch = _FakeLatestFetch(["2.0.0"])
    client = LatestVersionClient(fetch_version=fetch, clock=_Clock())
    client.lookup(NPM_CODEX)
    results = cached_latest_versions_by_source(
        {"a": NPM_CODEX, "b": None, "c": LatestVersionSource(NPM_REGISTRY, "uncached")},
        client,
    )
    assert results["a"] is not None and results["a"].version == "2.0.0"
    assert results["b"] is None
    assert results["c"] is None
    assert len(fetch.calls) == 1
