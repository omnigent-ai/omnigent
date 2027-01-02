"""Verified in-place update of one harness CLI on a host.

The update reuses the installer that ``omnigent setup`` runs. It differs from
the UI install in three ways: it runs even when the CLI is already present,
it refuses to run while sessions are live unless forced, and it counts as a
success only when the installed version moved past the version read before
the run. A failed upgrade that leaves the old binary in place is a failure.
"""

from __future__ import annotations

from dataclasses import dataclass

from omnigent.harness_versions import (
    STATUS_OK,
    LatestVersionClient,
    classify_harness_version,
    default_latest_version_client,
    parse_version,
)
from omnigent.onboarding.harness_install import (
    _all_harness_install,
    harness_cli_version_probe,
    harness_install_key_for,
    harness_install_spec,
    try_install_harness_cli,
)

UPDATE_STATUS_OK = "ok"
"""The installed version advanced past its pre-update value."""
UPDATE_STATUS_NOOP = "noop"
"""The CLI was already at or above the latest known version; nothing ran."""
UPDATE_STATUS_BUSY = "busy"
"""Refused because sessions are running and the update was not forced."""
UPDATE_STATUS_FAILED = "failed"
"""The installer failed, or the version did not advance."""
UPDATE_STATUS_UNSUPPORTED = "unsupported"
"""The harness has no install spec that the UI may upgrade."""


@dataclass(frozen=True)
class HarnessUpdateOutcome:
    """Result of :func:`update_harness_cli`.

    :param status: One of the ``UPDATE_STATUS_*`` constants.
    :param version_before: Installed version read before the run, or ``None``.
    :param version_after: Installed version read after the run, or ``None``.
    :param running_sessions: The count that caused a ``busy`` refusal, else ``None``.
    :param error: The reason for a ``failed`` outcome, e.g.
        ``"installer completed but 'claude' is still 2.1.160"``; else ``None``.
    """

    status: str
    version_before: str | None = None
    version_after: str | None = None
    running_sessions: int | None = None
    error: str | None = None


def updatable_install_key(harness: str) -> str | None:
    """Return the install key for *harness* when its spec allows a UI update.

    The spec's ``ui_updatable`` flag decides, so a harness a host plugin adds is
    updatable the same way a core one is.

    :param harness: A report identifier, e.g. ``"claude"``, ``"codex-native"``,
        or a plugin key.
    :returns: The install key (e.g. ``"anthropic"``), or ``None`` when the harness
        has no install spec or its spec is not UI-updatable (curl or brew CLIs,
        SDK harnesses).
    """
    key = harness_install_key_for(harness)
    if key is None:
        return None
    spec = _all_harness_install().get(key)
    return key if spec is not None and spec.ui_updatable else None


def update_harness_cli(
    harness: str,
    *,
    force: bool,
    running_sessions: int,
    client: LatestVersionClient | None = None,
) -> HarnessUpdateOutcome:
    """Upgrade *harness*'s CLI to its latest version and verify the result.

    :param harness: A report identifier, e.g. ``"claude"`` or ``"codex-native"``.
    :param force: Run the update even while *running_sessions* is non-zero.
    :param running_sessions: Live runners on this host, used for the busy check.
    :param client: The latest-version client; defaults to the process-wide one.
    :returns: The :class:`HarnessUpdateOutcome`. It never raises for an
        expected failure; the caller maps it onto the frame.
    """
    key = updatable_install_key(harness)
    if key is None:
        return HarnessUpdateOutcome(
            UPDATE_STATUS_UNSUPPORTED, error=f"harness {harness!r} cannot be updated from the UI"
        )
    if running_sessions and not force:
        return HarnessUpdateOutcome(UPDATE_STATUS_BUSY, running_sessions=running_sessions)
    binary_present, before = harness_cli_version_probe(key)
    spec = harness_install_spec(key)
    if not binary_present or spec is None:
        return HarnessUpdateOutcome(
            UPDATE_STATUS_FAILED,
            error=f"{harness!r} is not installed; install it before updating",
        )
    source = spec.latest_source()
    lookup = None
    if source is not None:
        lookup = (client or default_latest_version_client()).lookup(source)
    latest = lookup.version if lookup is not None else None
    if (
        classify_harness_version(
            binary_present=True, installed=before, minimum=spec.min_version, latest=latest
        )
        == STATUS_OK
        and before is not None
        and parse_version(before) is not None
    ):
        return HarnessUpdateOutcome(
            UPDATE_STATUS_NOOP, version_before=before, version_after=before
        )
    result = try_install_harness_cli(key, previous_version=before)
    _, after = harness_cli_version_probe(key)
    if not result.installed:
        return HarnessUpdateOutcome(
            UPDATE_STATUS_FAILED,
            version_before=before,
            version_after=after,
            error=result.reason or "update failed",
        )
    return HarnessUpdateOutcome(UPDATE_STATUS_OK, version_before=before, version_after=after)
