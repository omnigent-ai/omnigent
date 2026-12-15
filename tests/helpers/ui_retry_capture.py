"""Record Playwright artifacts only on the test attempts whose failure is reported.

With ``retain-on-failure`` and ``only-on-failure``, pytest-playwright traces,
films and screenshots every test, then deletes it all when the test passes.
When pytest-rerunfailures will retry a failed attempt, the first attempt's
artifacts are never needed: a failure there is retried, and the retry records
its own. So the first attempt of a retryable test runs with those options off,
and every other attempt records as configured. An option set to ``on`` keeps
every test's artifacts, so it stays on.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

import pytest
import pytest_rerunfailures

CAPTURE_OPTIONS = ("tracing", "video", "screenshot")
# The modes that keep a test's artifacts only when it fails.
_FAILURE_ONLY_MODES = ("retain-on-failure", "only-on-failure")
# pytest-rerunfailures' option dests, which are also its flaky marker's kwargs.
_RERUN_FILTERS = ("only_rerun", "rerun_except")

_CONFIGURED_KEY = pytest.StashKey[dict[str, str]]()


def records_attempt(attempt: int, reruns: int) -> bool:
    """Whether ``attempt`` (1-based) records artifacts when ``reruns`` retries remain possible.

    :param attempt: pytest-rerunfailures' ``item.execution_count``.
    :param reruns: Retries the test is allowed; 0 when it cannot be retried.
    :returns: False only for a first attempt that a retry can follow.
    """
    return reruns <= 0 or attempt > 1


def effective_reruns(item: pytest.Item) -> int:
    """Return how many retries pytest-rerunfailures is sure to give ``item`` after a failure.

    Counts ``--reruns`` and ``@pytest.mark.flaky(reruns=...)`` the way the
    plugin does. It is 0 when the plugin is disabled, when the marker's
    ``condition`` rules retries out, or when a rerun filter is set, because the
    filter decides from the failure itself whether to retry it.
    """
    # Registered as "rerunfailures" by its entry point, or by module name via -p.
    if not item.config.pluginmanager.is_registered(pytest_rerunfailures):
        return 0
    if _has_rerun_filter(item) or not pytest_rerunfailures.get_reruns_condition(item):
        return 0
    return pytest_rerunfailures.get_reruns_count(item) or 0


def _has_rerun_filter(item: pytest.Item) -> bool:
    """Whether ``--only-rerun``, ``--rerun-except`` or the marker's equivalents apply."""
    marker = item.get_closest_marker("flaky")
    marker_kwargs = marker.kwargs if marker is not None else {}
    return any(
        getattr(item.config.option, name, None) or name in marker_kwargs for name in _RERUN_FILTERS
    )


def start_attempt(item: pytest.Item) -> None:
    """Apply this attempt's capture options before its fixtures are set up."""
    configured = _configured(item.config)
    attempt = getattr(item, "execution_count", 1)
    if records_attempt(attempt, effective_reruns(item)):
        _apply(item.config, configured)
    else:
        _apply(
            item.config,
            {
                name: "off" if value in _FAILURE_ONLY_MODES else value
                for name, value in configured.items()
            },
        )


def finish_attempt(config: pytest.Config) -> None:
    """Restore the configured capture options once the attempt's teardown is reported."""
    _apply(config, _configured(config))


@contextmanager
def configured_capture(config: pytest.Config) -> Iterator[None]:
    """Use the configured capture options while building fixtures that outlive an attempt."""
    configured = _configured(config)
    current = {name: getattr(config.option, name) for name in configured}
    _apply(config, configured)
    try:
        yield
    finally:
        _apply(config, current)


def _configured(config: pytest.Config) -> dict[str, str]:
    """Return the capture options from the command line, read before any attempt changes them."""
    if _CONFIGURED_KEY not in config.stash:
        config.stash[_CONFIGURED_KEY] = {
            name: getattr(config.option, name)
            for name in CAPTURE_OPTIONS
            if hasattr(config.option, name)
        }
    return config.stash[_CONFIGURED_KEY]


def _apply(config: pytest.Config, values: Mapping[str, str]) -> None:
    for name, value in values.items():
        setattr(config.option, name, value)
