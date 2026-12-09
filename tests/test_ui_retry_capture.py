"""E2E UI tests record Playwright artifacts only on attempts whose failure is reported."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.helpers.ui_retry_capture import records_attempt

pytest_plugins = ["pytester"]

_CONFIGURED = ["retain-on-failure", "retain-on-failure", "only-on-failure"]
_OFF = ["off", "off", "off"]
_CAPTURE_ARGS = (
    "-p",
    "pytest_playwright.pytest_playwright",
    "--tracing=retain-on-failure",
    "--video=retain-on-failure",
    "--screenshot=only-on-failure",
)

# Each attempt logs the capture options it ran with.
_ATTEMPT_LOG = """
import json
import os
from pathlib import Path

import pytest

LOG = Path(os.environ["CAPTURE_LOG"])


def _attempt(request, api_request_contexts, failing_attempts=0):
    option = request.config.option
    attempt = getattr(request.node, "execution_count", 1)
    with LOG.open("a") as log:
        record = {
            "test": request.node.name,
            "attempt": attempt,
            "options": [option.tracing, option.video, option.screenshot],
            "api_request_tracing": api_request_contexts is not None,
        }
        log.write(json.dumps(record) + "\\n")
    if attempt <= failing_attempts:
        pytest.fail(f"attempt {attempt} fails")
"""

# The first test is a first attempt that can be retried, so it also checks that
# pytest-playwright's API request tracing is still set up from the configured --tracing.
_JOURNEYS = (
    _ATTEMPT_LOG
    + """

def test_retried_by_the_command_line(request, _pw_api_request_contexts):
    _attempt(request, _pw_api_request_contexts, failing_attempts=1)


@pytest.mark.flaky(reruns=2)
def test_retried_twice_by_its_marker(request, _pw_api_request_contexts):
    _attempt(request, _pw_api_request_contexts, failing_attempts=2)


@pytest.mark.flaky(reruns=1, condition=False)
def test_not_retried_by_its_condition(request, _pw_api_request_contexts):
    _attempt(request, _pw_api_request_contexts)


@pytest.mark.flaky(reruns=0)
def test_not_retried_by_its_marker(request, _pw_api_request_contexts):
    _attempt(request, _pw_api_request_contexts)
"""
)


@pytest.mark.parametrize(
    ("attempt", "reruns", "expected"),
    [
        (1, 0, True),
        (1, 1, False),
        (2, 1, True),
        (1, 2, False),
        (2, 2, True),
        (3, 2, True),
    ],
)
def test_only_a_retryable_first_attempt_skips_recording(
    attempt: int, reruns: int, expected: bool
) -> None:
    assert records_attempt(attempt, reruns) is expected


def _run_journeys(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, journeys: str, *args: str
) -> tuple[pytest.RunResult, dict[str, list[dict]]]:
    """Run the journeys under the E2E UI conftest; return each test's attempts in order."""
    root = str(Path(__file__).resolve().parents[1])
    log = pytester.path / "capture.jsonl"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([root, os.environ.get("PYTHONPATH", "")]))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("CAPTURE_LOG", str(log))
    monkeypatch.delenv("OMNIGENT_E2E_RECORD_DIR", raising=False)
    pytester.makeconftest('pytest_plugins = ["tests.e2e_ui.conftest"]\n')
    pytester.makepyfile(journeys)
    result = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider", *_CAPTURE_ARGS, *args)
    attempts: dict[str, list[dict]] = {}
    for line in log.read_text().splitlines():
        record = json.loads(line)
        attempts.setdefault(record.pop("test"), []).append(record)
    return result, attempts


def _outcomes(result: pytest.RunResult) -> dict[str, int]:
    """Return the passed, failed and rerun counts from the run's summary line."""
    outcomes = result.parseoutcomes()
    return {key: outcomes[key] for key in ("passed", "failed", "rerun") if key in outcomes}


def test_retried_tests_record_only_on_their_retries(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, attempts = _run_journeys(
        pytester, monkeypatch, _JOURNEYS, "-p", "pytest_rerunfailures", "--reruns=1"
    )

    assert _outcomes(result) == {"passed": 4, "rerun": 3}
    assert attempts == {
        "test_retried_by_the_command_line": [
            {"attempt": 1, "options": _OFF, "api_request_tracing": True},
            {"attempt": 2, "options": _CONFIGURED, "api_request_tracing": True},
        ],
        "test_retried_twice_by_its_marker": [
            {"attempt": 1, "options": _OFF, "api_request_tracing": True},
            {"attempt": 2, "options": _CONFIGURED, "api_request_tracing": True},
            {"attempt": 3, "options": _CONFIGURED, "api_request_tracing": True},
        ],
        "test_not_retried_by_its_condition": [
            {"attempt": 1, "options": _CONFIGURED, "api_request_tracing": True},
        ],
        "test_not_retried_by_its_marker": [
            {"attempt": 1, "options": _CONFIGURED, "api_request_tracing": True},
        ],
    }


@pytest.mark.parametrize(
    "args",
    [("-p", "pytest_rerunfailures", "--reruns=0"), ()],
    ids=["no-reruns", "plugin-disabled"],
)
def test_tests_without_a_retry_record_on_their_only_attempt(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    result, attempts = _run_journeys(pytester, monkeypatch, _JOURNEYS, *args)

    assert attempts["test_retried_by_the_command_line"] == [
        {"attempt": 1, "options": _CONFIGURED, "api_request_tracing": True},
    ]
    if args:
        # The marker still allows two retries when --reruns allows none.
        assert _outcomes(result) == {"passed": 3, "failed": 1, "rerun": 2}
        assert [entry["options"] for entry in attempts["test_retried_twice_by_its_marker"]] == [
            _OFF,
            _CONFIGURED,
            _CONFIGURED,
        ]
    else:
        assert _outcomes(result) == {"passed": 2, "failed": 2}
        assert attempts["test_retried_twice_by_its_marker"] == [
            {"attempt": 1, "options": _CONFIGURED, "api_request_tracing": True},
        ]


@pytest.mark.parametrize(
    ("marker", "args"),
    [
        ("", ("--only-rerun=AssertionError",)),
        ("", ("--rerun-except=Failed",)),
        ('@pytest.mark.flaky(reruns=1, only_rerun="AssertionError")', ()),
        ('@pytest.mark.flaky(reruns=1, rerun_except="Failed")', ()),
    ],
    ids=["only-rerun-option", "rerun-except-option", "only-rerun-marker", "rerun-except-marker"],
)
def test_a_rerun_filter_makes_the_first_attempt_record(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    marker: str,
    args: tuple[str, ...],
) -> None:
    journey = (
        _ATTEMPT_LOG
        + f"""

{marker}
def test_filtered(request, _pw_api_request_contexts):
    _attempt(request, _pw_api_request_contexts, failing_attempts=1)
"""
    )

    result, attempts = _run_journeys(
        pytester, monkeypatch, journey, "-p", "pytest_rerunfailures", "--reruns=1", *args
    )

    # The filter does not retry the Failed error, so the first attempt is final.
    assert _outcomes(result) == {"failed": 1}
    assert attempts == {
        "test_filtered": [{"attempt": 1, "options": _CONFIGURED, "api_request_tracing": True}],
    }
