"""Per-harness installed-versus-latest report for one host.

Each row covers one CLI harness (from its install spec) or one SDK or pip-extra
harness (from its :class:`~omnigent.harness_install_spec.HarnessVersionSource`).
The host answers ``GET /v1/hosts/{id}/harnesses/report`` with these rows, and
the update action is offered only for a row :func:`build_harness_report` marks
``can_update``.
"""

from __future__ import annotations

import importlib.metadata
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from omnigent.harness_install_spec import HarnessVersionSource, LatestVersionSource
from omnigent.harness_plugins import harness_version_sources
from omnigent.harness_versions import (
    LATEST_VERSION_MAX_WORKERS,
    STATUS_TOO_OLD,
    STATUS_UPDATE_AVAILABLE,
    LatestVersionClient,
    LatestVersionLookup,
    cached_latest_versions_by_source,
    classify_harness_version,
    default_latest_version_client,
    latest_versions_by_source,
)
from omnigent.onboarding.harness_install import (
    _UI_INSTALLABLE_HARNESS_TO_KEY,
    _all_harness_install,
    harness_cli_version_probe,
)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HarnessReportRow:
    """One harness's installed, minimum, and latest versions with its status.

    :param harness: The identifier the update route accepts, e.g. ``"claude"``
        or ``"cursor"``.
    :param display: Human label for the UI, e.g. ``"Claude"``.
    :param installed_version: The installed version, or ``None`` when missing or
        unreadable.
    :param minimum_version: The lowest supported version, or ``None``.
    :param latest_version: The newest published version, or ``None`` when the
        source is unknown or no version could be fetched.
    :param latest_source: The registry kind that answered, e.g. ``"npm"``, or
        ``None`` when no source is declared.
    :param latest_error: The failure class from the latest-version lookup, e.g.
        ``"URLError"``; ``None`` when the lookup succeeded or was not attempted.
    :param latest_checked_at: UTC time of the registry attempt behind
        ``latest_version``, e.g. ``"2026-12-16T22:47:03+00:00"``; ``None`` when no
        lookup ran or is cached.
    :param status: One of the statuses in :mod:`omnigent.harness_versions`.
    :param can_update: Whether the update action is offered for this row.
    """

    harness: str
    display: str
    installed_version: str | None
    minimum_version: str | None
    latest_version: str | None
    latest_source: str | None
    latest_error: str | None
    latest_checked_at: str | None
    status: str
    can_update: bool

    def as_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable row for the host reply and the REST route."""
        return asdict(self)


@dataclass(frozen=True)
class _ProbedHarness:
    """Local facts about one harness, gathered before any network lookup."""

    harness: str
    display: str
    binary_present: bool
    installed_version: str | None
    minimum_version: str | None
    latest_source: LatestVersionSource | None
    updatable: bool


def _report_id_for_install_key(install_key: str) -> str:
    """Return the identifier the install and update routes accept for *install_key*.

    Prefers the UI-installable spelling (``"anthropic"`` becomes ``"claude"``) so a
    row's ``harness`` round-trips through ``ui_install_key``.
    """
    for ui_id, mapped in _UI_INSTALLABLE_HARNESS_TO_KEY.items():
        if mapped == install_key:
            return ui_id
    return install_key


def _probe_cli_harness(install_key: str) -> _ProbedHarness:
    """Read one CLI harness's installed version and spec metadata."""
    spec = _all_harness_install()[install_key]
    binary_present, installed = harness_cli_version_probe(install_key)
    return _ProbedHarness(
        harness=_report_id_for_install_key(install_key),
        display=spec.display,
        binary_present=binary_present,
        installed_version=installed,
        minimum_version=spec.min_version,
        latest_source=spec.latest_source(),
        updatable=spec.ui_updatable,
    )


def _probe_distribution_harness(key: str, source: HarnessVersionSource) -> _ProbedHarness:
    """Read one SDK or pip-extra harness's installed distribution version.

    A source with no distribution is reported as present with an unknown version,
    so it reads as "unknown" rather than "missing".
    """
    installed: str | None = None
    binary_present = True
    if source.distribution is not None:
        try:
            installed = importlib.metadata.version(source.distribution)
        except importlib.metadata.PackageNotFoundError:
            binary_present = False
    return _ProbedHarness(
        harness=key,
        display=source.display,
        binary_present=binary_present,
        installed_version=installed,
        minimum_version=None,
        latest_source=source.latest,
        updatable=False,
    )


def _unambiguous_version_sources() -> dict[str, HarnessVersionSource]:
    """Return plugin version sources whose key does not name a CLI row.

    A plugin key equal to a CLI row id would give two rows one identifier, so such
    a source is dropped with a warning and the CLI row keeps the id.
    """
    cli_row_ids = {_report_id_for_install_key(key) for key in _all_harness_install()}
    sources: dict[str, HarnessVersionSource] = {}
    for key, source in harness_version_sources().items():
        if key in cli_row_ids:
            _logger.warning("ignoring harness version source %r: it names a CLI row", key)
            continue
        sources[key] = source
    return sources


def _probe_all(
    install_keys: list[str], version_sources: dict[str, HarnessVersionSource]
) -> list[_ProbedHarness]:
    """Probe every harness with a bounded pool, so hung CLIs do not run back to back."""
    with ThreadPoolExecutor(
        max_workers=LATEST_VERSION_MAX_WORKERS, thread_name_prefix="harness-report-probe"
    ) as executor:
        cli_futures = [executor.submit(_probe_cli_harness, key) for key in install_keys]
        distribution_futures = [
            executor.submit(_probe_distribution_harness, key, source)
            for key, source in version_sources.items()
        ]
        return [future.result() for future in cli_futures + distribution_futures]


def _utc_iso(epoch_seconds: float) -> str:
    """Render a wall-clock epoch as an ISO 8601 UTC timestamp."""
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).isoformat()


def build_harness_report(
    client: LatestVersionClient | None = None,
    *,
    check_latest: bool = False,
) -> list[HarnessReportRow]:
    """Build the report for this host's harnesses.

    Installed versions are always read locally. With *check_latest*, latest versions
    are looked up through the client. Otherwise only still-fresh cached lookups are
    used, so a default call sends no network traffic yet shows an earlier check.
    Rows are ordered by display name.

    :param client: The latest-version client; defaults to the process-wide one.
    :param check_latest: Look up each harness's newest published version now.
    :returns: One :class:`HarnessReportRow` per harness, e.g.
        ``HarnessReportRow(harness="claude", display="Claude", ...)``.
    """
    resolved_client = client or default_latest_version_client()
    probed = _probe_all(sorted(_all_harness_install()), _unambiguous_version_sources())
    # Index-keyed so a plugin key can never collide with a CLI row's id.
    sources = {str(index): harness.latest_source for index, harness in enumerate(probed)}
    lookups: dict[str, LatestVersionLookup | None] = (
        latest_versions_by_source(sources, resolved_client)
        if check_latest
        else cached_latest_versions_by_source(sources, resolved_client)
    )
    report: list[HarnessReportRow] = []
    for index, harness in enumerate(probed):
        lookup: LatestVersionLookup | None = lookups.get(str(index))
        latest_version = lookup.version if lookup is not None else None
        status = classify_harness_version(
            binary_present=harness.binary_present,
            installed=harness.installed_version,
            minimum=harness.minimum_version,
            latest=latest_version,
        )
        report.append(
            HarnessReportRow(
                harness=harness.harness,
                display=harness.display,
                installed_version=harness.installed_version,
                minimum_version=harness.minimum_version,
                latest_version=latest_version,
                latest_source=(
                    harness.latest_source.kind if harness.latest_source is not None else None
                ),
                latest_error=lookup.error if lookup is not None else None,
                latest_checked_at=(
                    _utc_iso(lookup.checked_at)
                    if lookup is not None and lookup.checked_at is not None
                    else None
                ),
                status=status,
                can_update=harness.updatable
                and status in (STATUS_TOO_OLD, STATUS_UPDATE_AVAILABLE),
            )
        )
    return sorted(report, key=lambda row: row.display.casefold())
