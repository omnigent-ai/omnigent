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

# Loads the E2E UI conftest and logs each attempt's capture options as JSON lines:
# before it starts, while its teardown report is made, and once it has finished.
_CONFTEST = """
import json
import os
from pathlib import Path

pytest_plugins = ["tests.e2e_ui.conftest"]

LOG = Path(os.environ["CAPTURE_LOG"])
_CONFIG = []
_STARTS = {}
_FINISHED = {}


def write(config, test, attempt, point, **details):
    option = config.option
    record = {
        "test": test,
        "attempt": attempt,
        "point": point,
        "options": [option.tracing, option.video, option.screenshot],
        **details,
    }
    with LOG.open("a") as handle:
        handle.write(json.dumps(record) + "\\n")


def log(item, point, **details):
    write(item.config, item.name, getattr(item, "execution_count", 1), point, **details)


def pytest_configure(config):
    _CONFIG.append(config)


def pytest_runtest_logstart(nodeid, location):
    attempt = _STARTS[nodeid] = _STARTS.get(nodeid, 0) + 1
    write(_CONFIG[0], nodeid.split("::")[-1], attempt, "start")


def pytest_runtest_makereport(item, call):
    if call.when == "teardown":
        log(item, "teardown report")
        _FINISHED[item.nodeid] = item


def pytest_runtest_logfinish(nodeid, location):
    log(_FINISHED.pop(nodeid), "after")
"""

# Each attempt also logs its options at setup, with what the changed fixtures
# gave it, and at fixture teardown. ``failing`` makes the first N attempts fail.
_ATTEMPT = """
import pytest

from conftest import log


@pytest.fixture(scope="session")
def playwright():
    # pytest-playwright's default context options need it; nothing launches.
    return object()


@pytest.fixture
def failing(request, browser_context_args, _pw_api_request_contexts):
    log(
        request.node,
        "setup",
        record_video_dir="record_video_dir" in browser_context_args,
        api_request_tracing=_pw_api_request_contexts is not None,
    )
    yield lambda attempts: _fail_first(request.node, attempts)
    log(request.node, "teardown")


def _fail_first(item, attempts):
    attempt = getattr(item, "execution_count", 1)
    if attempt <= attempts:
        pytest.fail(f"attempt {attempt} fails")
"""

# The first test is a first attempt that can be retried, so it also checks that
# pytest-playwright's API request tracing is still set up from the configured --tracing.
_JOURNEYS = (
    _ATTEMPT
    + """

def test_retried_by_the_command_line(failing):
    failing(1)


@pytest.mark.flaky(reruns=2)
def test_retried_twice_by_its_marker(failing):
    failing(2)


@pytest.mark.flaky(reruns=1, condition=False)
def test_not_retried_by_its_condition(failing):
    failing(0)


@pytest.mark.flaky(reruns=0)
def test_not_retried_by_its_marker(failing):
    failing(0)
"""
)

# The first attempt fails in setup or in teardown instead of in the test, and a
# later test that cannot be retried runs after both.
_PHASE_FAILURES = (
    _ATTEMPT
    + """

@pytest.fixture
def setup_fails_once(request):
    if request.node.execution_count == 1:
        raise RuntimeError("setup fails on the first attempt")


@pytest.fixture
def teardown_fails_once(request):
    yield
    if request.node.execution_count == 1:
        raise RuntimeError("teardown fails on the first attempt")


def test_setup_fails_once(failing, setup_fails_once):
    failing(0)


def test_teardown_fails_once(failing, teardown_fails_once):
    failing(0)


@pytest.mark.flaky(reruns=0)
def test_later_test_cannot_be_retried(failing):
    failing(0)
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


def _attempt(records: bool) -> dict:
    """What one attempt logs when it records artifacts, or when it does not."""
    options = _CONFIGURED if records else _OFF
    return {
        "start": _CONFIGURED,
        "setup": options,
        "teardown": options,
        "teardown report": options,
        "after": _CONFIGURED,
        "record_video_dir": records,
        "api_request_tracing": True,
    }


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
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(journeys)
    result = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider", *_CAPTURE_ARGS, *args)
    by_attempt: dict[str, dict[int, dict]] = {}
    for line in log.read_text().splitlines():
        record = json.loads(line)
        entry = by_attempt.setdefault(record.pop("test"), {}).setdefault(record.pop("attempt"), {})
        entry[record.pop("point")] = record.pop("options")
        entry.update(record)
    attempts = {
        test: [entries[n] for n in sorted(entries)] for test, entries in by_attempt.items()
    }
    return result, attempts


def _outcomes(result: pytest.RunResult) -> dict[str, int]:
    """Return the passed, failed, error and rerun counts from the run's summary line."""
    outcomes = result.parseoutcomes()
    return {
        key: outcomes[key] for key in ("passed", "failed", "errors", "rerun") if key in outcomes
    }


def test_retried_tests_record_only_on_their_retries(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, attempts = _run_journeys(
        pytester, monkeypatch, _JOURNEYS, "-p", "pytest_rerunfailures", "--reruns=1"
    )

    assert _outcomes(result) == {"passed": 4, "rerun": 3}
    assert attempts == {
        "test_retried_by_the_command_line": [_attempt(False), _attempt(True)],
        "test_retried_twice_by_its_marker": [_attempt(False), _attempt(True), _attempt(True)],
        "test_not_retried_by_its_condition": [_attempt(True)],
        "test_not_retried_by_its_marker": [_attempt(True)],
    }


def test_an_option_set_to_on_still_records_a_first_attempt(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, attempts = _run_journeys(
        pytester, monkeypatch, _JOURNEYS, "-p", "pytest_rerunfailures", "--reruns=1", "--video=on"
    )

    # --video=on keeps every test's video, so only the failure-only options turn off.
    assert _outcomes(result) == {"passed": 4, "rerun": 3}
    first, retry = attempts["test_retried_by_the_command_line"]
    assert (first["setup"], first["record_video_dir"]) == (["off", "on", "off"], True)
    assert retry["setup"] == ["retain-on-failure", "on", "only-on-failure"]


def test_setup_and_teardown_failures_are_retried_and_restore_the_options(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, attempts = _run_journeys(
        pytester,
        monkeypatch,
        _PHASE_FAILURES,
        "-p",
        "pytest_rerunfailures",
        "--reruns=1",
        "--rerun-show-tracebacks",
    )

    result.stdout.fnmatch_lines(["*RuntimeError: setup fails on the first attempt*"])
    result.stdout.fnmatch_lines(["*RuntimeError: teardown fails on the first attempt*"])
    # The first attempt that fails in teardown passed its call, so it counts too.
    assert _outcomes(result) == {"passed": 4, "rerun": 2}
    # Each failing first attempt ran without recording and still ended with the
    # configured options, which its retry and the later test start from.
    assert attempts == {
        "test_setup_fails_once": [_attempt(False), _attempt(True)],
        "test_teardown_fails_once": [_attempt(False), _attempt(True)],
        "test_later_test_cannot_be_retried": [_attempt(True)],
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

    assert attempts["test_retried_by_the_command_line"] == [_attempt(True)]
    if args:
        # The marker still allows two retries when --reruns allows none.
        assert _outcomes(result) == {"passed": 3, "failed": 1, "rerun": 2}
        assert attempts["test_retried_twice_by_its_marker"] == [
            _attempt(False),
            _attempt(True),
            _attempt(True),
        ]
    else:
        assert _outcomes(result) == {"passed": 2, "failed": 2}
        assert attempts["test_retried_twice_by_its_marker"] == [_attempt(True)]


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
        _ATTEMPT
        + f"""

{marker}
def test_filtered(failing):
    failing(1)
"""
    )

    result, attempts = _run_journeys(
        pytester, monkeypatch, journey, "-p", "pytest_rerunfailures", "--reruns=1", *args
    )

    # The filter does not retry the Failed error, so the first attempt is final.
    assert _outcomes(result) == {"failed": 1}
    assert attempts == {"test_filtered": [_attempt(True)]}
