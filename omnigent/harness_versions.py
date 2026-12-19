"""Installed-versus-latest comparison for the host harness report.

The host reports, for each harness, the installed version, the minimum version
its install spec allows, the newest published version, and a status. This
module holds the pure parts: classifying a status, reading a registry payload
into a version, and a bounded, TTL-cached client for the latest version.

The client is offline-tolerant. A failed lookup keeps the last good version
and records the error class, and a failure is retried after a short backoff
rather than on every report. Nothing here runs in the background: lookups
happen only when a report or an update is requested.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from packaging.version import InvalidVersion, Version

from omnigent.harness_install_spec import (
    GITHUB_RELEASE,
    NPM_REGISTRY,
    PYPI_PROJECT,
    LatestVersionSource,
)
from omnigent.update_check import index_latest_version, update_checks_disabled

STATUS_OK = "ok"
STATUS_UPDATE_AVAILABLE = "update-available"
STATUS_TOO_OLD = "too-old"
STATUS_MISSING = "missing"
STATUS_UNKNOWN = "unknown"

LATEST_VERSION_TIMEOUT_S = 5.0
"""Wall-clock cap on one registry request, e.g. ``5.0``."""
LATEST_VERSION_TTL_S = 3600.0
"""How long a fetched latest version is reused before the next lookup."""
LATEST_VERSION_RETRY_BACKOFF_S = 300.0
"""Lifetime of a failed lookup, so an offline host does not refetch on each report."""
LATEST_VERSION_CACHE_MAX_ENTRIES = 64
"""Upper bound on cached sources; the oldest entry is evicted first."""
LATEST_VERSION_MAX_WORKERS = 4
"""Concurrent registry lookups when building one report."""

_MAX_REGISTRY_RESPONSE_BYTES = 1024 * 1024
_LEADING_SEMVER_RE = re.compile(r"^(\d+\.\d+\.\d+)")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NPM_DEFAULT_REGISTRY = "https://registry.npmjs.org"

FetchLatestVersion = Callable[[LatestVersionSource, float], str | None]


def parse_version(text: str | None) -> Version | None:
    """Parse a version string, tolerating a non-PEP 440 leading ``X.Y.Z``.

    :param text: A version, e.g. ``"0.146.0-alpha.9.2"`` or ``"2026.06.22"``.
    :returns: The parsed :class:`~packaging.version.Version`, or ``None``
        when the text is empty or has no usable version.
    """
    if not text:
        return None
    try:
        return Version(text)
    except InvalidVersion:
        match = _LEADING_SEMVER_RE.match(text)
        if match is None:
            return None
        try:
            return Version(match.group(1))
        except InvalidVersion:
            return None


def classify_harness_version(
    *,
    binary_present: bool,
    installed: str | None,
    minimum: str | None,
    latest: str | None,
) -> str:
    """Return the report status for one harness.

    :param binary_present: Whether the CLI (or distribution) is installed at all.
    :param installed: The installed version, e.g. ``"2.1.160"``; ``None`` when
        it could not be read (probe timed out or unparseable).
    :param minimum: The lowest supported version, e.g. ``"2.1.161"``, or ``None``.
    :param latest: The newest published version, e.g. ``"2.1.170"``, or ``None``
        when no source is known or the lookup failed.
    :returns: One of :data:`STATUS_MISSING`, :data:`STATUS_UNKNOWN`,
        :data:`STATUS_TOO_OLD`, :data:`STATUS_UPDATE_AVAILABLE`, or
        :data:`STATUS_OK`. A too-old version outranks an available update, since
        the minimum is the one that blocks launches.
    """
    if not binary_present:
        return STATUS_MISSING
    installed_version = parse_version(installed)
    if installed_version is None:
        return STATUS_UNKNOWN
    minimum_version = parse_version(minimum)
    if minimum_version is not None and installed_version < minimum_version:
        return STATUS_TOO_OLD
    latest_version = parse_version(latest)
    if latest_version is not None and installed_version < latest_version:
        return STATUS_UPDATE_AVAILABLE
    return STATUS_OK


def npm_registry_base() -> str:
    """Return the npm registry the npm installer reads, without its trailing slash.

    Precedence matches npm: the ``npm_config_registry`` environment variable,
    then the ``registry=`` line of the user's ``~/.npmrc``, then npmjs.org.

    :returns: The registry base URL, e.g. ``"https://registry.npmjs.org"``.
    """
    for variable in ("NPM_CONFIG_REGISTRY", "npm_config_registry"):
        value = os.environ.get(variable, "").strip()
        if value:
            return value.rstrip("/")
    try:
        npmrc_text = (Path.home() / ".npmrc").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        npmrc_text = ""
    match = re.search(r"^\s*registry\s*=\s*(\S+)\s*$", npmrc_text, re.MULTILINE)
    if match is not None:
        return match.group(1).rstrip("/")
    return _NPM_DEFAULT_REGISTRY


def latest_version_url(source: LatestVersionSource) -> str:
    """Return the registry URL that answers for *source*'s newest version.

    PyPI sources are not JSON URLs; they are read through the package index
    (see :func:`fetch_latest_version_for_source`).

    :param source: The source, e.g. ``LatestVersionSource("npm", "@openai/codex")``.
    :returns: An ``https`` (or the configured ``http``) URL, e.g.
        ``"https://registry.npmjs.org/@openai%2Fcodex/latest"``.
    :raises ValueError: If the source kind is unknown or has no JSON endpoint, a
        GitHub name is not ``owner/repo``, or the npm registry is not an HTTP URL.
    """
    if source.kind == NPM_REGISTRY:
        registry = npm_registry_base()
        if not registry.startswith(("https://", "http://")):
            raise ValueError("npm registry must be an http(s) URL")
        return f"{registry}/{source.name.replace('/', '%2F')}/latest"
    if source.kind == GITHUB_RELEASE:
        if _GITHUB_REPO_RE.match(source.name) is None:
            raise ValueError(f"github release source must be owner/repo, not {source.name!r}")
        return f"https://api.github.com/repos/{source.name}/releases/latest"
    raise ValueError(f"unknown latest-version source kind {source.kind!r}")


def latest_version_from_payload(source: LatestVersionSource, payload: object) -> str | None:
    """Read the newest version out of a registry response.

    :param source: The source the payload was fetched for.
    :param payload: The decoded JSON body, e.g. the npm ``latest`` manifest.
    :returns: The version string, or ``None`` when the payload has none or it
        does not parse as a version.
    """
    if not isinstance(payload, Mapping):
        return None
    version: object = None
    if source.kind == NPM_REGISTRY:
        version = payload.get("version")
    elif source.kind == GITHUB_RELEASE:
        tag = payload.get("tag_name")
        version = tag.removeprefix("v") if isinstance(tag, str) else None
    if not isinstance(version, str) or parse_version(version) is None:
        return None
    return version


def fetch_registry_json(url: str, timeout_s: float) -> object:
    """Fetch and decode one registry response over HTTPS.

    :param url: The ``https`` URL from :func:`latest_version_url`.
    :param timeout_s: Seconds before the request is abandoned.
    :returns: The decoded JSON body.
    :raises OSError: On network or HTTP failure (``HTTPError`` included).
    :raises ValueError: When the body is not JSON or exceeds the size cap.
    """
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "omnigent-harness-report"},
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        body = response.read(_MAX_REGISTRY_RESPONSE_BYTES + 1)
    if len(body) > _MAX_REGISTRY_RESPONSE_BYTES:
        raise ValueError("registry response exceeds the size cap")
    return json.loads(body)


def fetch_latest_version_for_source(source: LatestVersionSource, timeout_s: float) -> str | None:
    """Ask the registry *source* names for its newest version.

    PyPI goes through the configured package index (``OMNIGENT_INDEX_URL``,
    uv/pip config, or pypi.org); npm and GitHub use their JSON endpoints.

    :param source: The registry to ask.
    :param timeout_s: Seconds before the request is abandoned.
    :returns: The version string, e.g. ``"2.1.170"``, or ``None`` when the index
        lists no release.
    :raises OSError: On network or HTTP failure.
    :raises ValueError: When the response has no usable version.
    """
    if source.kind == PYPI_PROJECT:
        return index_latest_version(source.name, timeout=timeout_s)
    payload = fetch_registry_json(latest_version_url(source), timeout_s)
    version = latest_version_from_payload(source, payload)
    if version is None:
        raise ValueError("registry response has no usable version")
    return version


@dataclass(frozen=True)
class LatestVersionLookup:
    """Outcome of one latest-version lookup.

    :param version: The newest known version, e.g. ``"1.2.4"``, or ``None``.
        It is kept from an earlier successful lookup when this one failed.
    :param error: The failure class name when this lookup failed, e.g.
        ``"URLError"``; ``None`` on success. Only the class is kept, never the
        message, which can echo a proxy or URL.
    """

    version: str | None
    error: str | None = None
    checked_at: float | None = None
    """Wall-clock epoch seconds of the registry attempt, e.g. ``1767600000.0``."""


@dataclass
class _CachedLatestVersion:
    version: str | None
    error: str | None
    expires_at: float
    checked_at: float | None = None


class LatestVersionClient:
    """Bounded, TTL-cached source of latest harness versions.

    :param fetch_version: Asks a registry for its newest version; the default is
        :func:`fetch_latest_version_for_source`. Injectable for tests.
    :param timeout_s: Per-request timeout, e.g. :data:`LATEST_VERSION_TIMEOUT_S`.
    :param ttl_s: Lifetime of a successful lookup.
    :param retry_backoff_s: Lifetime of a failed lookup before it is retried.
    :param max_entries: Cache bound; the oldest entry is evicted first.
    :param clock: Monotonic clock, injectable for tests.
    """

    def __init__(
        self,
        *,
        fetch_version: FetchLatestVersion = fetch_latest_version_for_source,
        timeout_s: float = LATEST_VERSION_TIMEOUT_S,
        ttl_s: float = LATEST_VERSION_TTL_S,
        retry_backoff_s: float = LATEST_VERSION_RETRY_BACKOFF_S,
        max_entries: int = LATEST_VERSION_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch_version = fetch_version
        self._timeout_s = timeout_s
        self._ttl_s = ttl_s
        self._retry_backoff_s = retry_backoff_s
        self._max_entries = max_entries
        self._clock = clock
        self._entries: dict[LatestVersionSource, _CachedLatestVersion] = {}
        self._lock = threading.Lock()

    def lookup(self, source: LatestVersionSource) -> LatestVersionLookup:
        """Return the newest version for *source*, fetching only when stale.

        :param source: The registry to ask, e.g. ``LatestVersionSource("npm", "@openai/codex")``.
        :returns: The :class:`LatestVersionLookup`. Never raises: a malformed
            source or a network failure is reported in ``error``. With
            ``OMNIGENT_NO_UPDATE_CHECK`` set, nothing is fetched and the result is
            empty with no error.
        """
        if update_checks_disabled():
            return LatestVersionLookup(None, None)
        now = self._clock()
        with self._lock:
            cached = self._entries.get(source)
        if cached is not None and now < cached.expires_at:
            return LatestVersionLookup(cached.version, cached.error, cached.checked_at)
        try:
            version = self._fetch_version(source, self._timeout_s)
            if version is None:
                raise ValueError("registry response has no usable version")
            fresh = _CachedLatestVersion(version, None, now + self._ttl_s, time.time())
        except (OSError, ValueError, TypeError, httpx.HTTPError) as exc:
            # Offline-tolerant: keep the last good version and back off before retrying.
            previous = cached.version if cached is not None else None
            fresh = _CachedLatestVersion(
                previous, type(exc).__name__, now + self._retry_backoff_s, time.time()
            )
        with self._lock:
            self._entries.pop(source, None)
            while len(self._entries) >= self._max_entries:
                self._entries.pop(next(iter(self._entries)))
            self._entries[source] = fresh
        return LatestVersionLookup(fresh.version, fresh.error, fresh.checked_at)

    def cached(self, source: LatestVersionSource) -> LatestVersionLookup | None:
        """Return a still-fresh successful lookup for *source*, without fetching.

        :param source: The registry whose cached newest version is wanted.
        :returns: The cached :class:`LatestVersionLookup` with its check time, or
            ``None`` when nothing fresh and successful is cached or update checks are off.
        """
        if update_checks_disabled():
            return None
        now = self._clock()
        with self._lock:
            entry = self._entries.get(source)
        if entry is None or now >= entry.expires_at or entry.error is not None:
            return None
        if entry.version is None:
            return None
        return LatestVersionLookup(entry.version, None, entry.checked_at)


_default_client: LatestVersionClient | None = None
_default_client_lock = threading.Lock()


def default_latest_version_client() -> LatestVersionClient:
    """Return the process-wide client, created on first use.

    :returns: The shared :class:`LatestVersionClient`, so every report in one
        host process reuses one cache.
    """
    global _default_client
    with _default_client_lock:
        if _default_client is None:
            _default_client = LatestVersionClient()
        return _default_client


def latest_versions_by_source(
    sources: Mapping[str, LatestVersionSource | None],
    client: LatestVersionClient,
) -> dict[str, LatestVersionLookup | None]:
    """Look up several sources with a bounded number of concurrent requests.

    :param sources: Map of report key to its source; ``None`` skips the lookup.
    :param client: The cache-backed client to ask.
    :returns: Map of report key to its lookup, or ``None`` for a skipped key.
    """
    pending = {key: source for key, source in sources.items() if source is not None}
    results: dict[str, LatestVersionLookup | None] = dict.fromkeys(sources)
    if not pending:
        return results
    with ThreadPoolExecutor(
        max_workers=min(LATEST_VERSION_MAX_WORKERS, len(pending)),
        thread_name_prefix="harness-latest-version",
    ) as executor:
        futures: dict[str, Any] = {
            key: executor.submit(client.lookup, source) for key, source in pending.items()
        }
        for key, future in futures.items():
            results[key] = future.result()
    return results


def cached_latest_versions_by_source(
    sources: Mapping[str, LatestVersionSource | None],
    client: LatestVersionClient,
) -> dict[str, LatestVersionLookup | None]:
    """Return fresh cached lookups for several sources, without any network request.

    :param sources: Map of report key to its source; ``None`` or an uncached source
        maps to ``None``.
    :param client: The client whose cache is read.
    :returns: Map of report key to its cached lookup, or ``None``.
    """
    return {
        key: client.cached(source) if source is not None else None
        for key, source in sources.items()
    }
