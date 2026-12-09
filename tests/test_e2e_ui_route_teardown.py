"""Closing a pytest-playwright context in the E2E UI suite unroutes it first."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

# A fake browser behind pytest-playwright's real ``context`` and ``new_context``
# fixtures; every call that matters is logged, one per line, by test.
_JOURNEYS = """
import os
from pathlib import Path

import pytest

LOG = Path(os.environ["ROUTE_LOG"])


def log(entry):
    with LOG.open("a") as handle:
        handle.write(f"{os.environ['PYTEST_CURRENT_TEST'].split(' ')[0]}|{entry}\\n")


class FakeTracing:
    def stop(self, **kwargs):
        log("tracing.stop")


class FakePage:
    def __init__(self, name, error=None):
        self.name = name
        self.error = error

    def unroute_all(self, behavior=None):
        log(f"{self.name}.unroute_all({behavior})")
        if self.error:
            raise RuntimeError(self.error)


class FakeContext:
    def __init__(self, pages, error=None):
        self.pages = pages
        self.error = error
        self.tracing = FakeTracing()

    def on(self, event, callback):
        pass

    def unroute_all(self, behavior=None):
        log(f"context.unroute_all({behavior})")
        if self.error:
            raise RuntimeError(self.error)

    def close(self, **kwargs):
        log("context.close")


class FakeBrowser:
    # Errors the next context's unroutes raise, by target name.
    errors = {}

    def new_context(self, **kwargs):
        errors, self.errors = self.errors, {}
        pages = [FakePage("first", errors.get("first")), FakePage("second")]
        return FakeContext(pages, errors.get("context"))


@pytest.fixture(scope="session")
def playwright():
    return object()


@pytest.fixture(scope="session")
def browser():
    return FakeBrowser()


def test_closed_at_teardown(context):
    log("body")


def test_closed_by_the_test(context):
    context.close()
    log("body")


def test_unroutes_the_rest_when_a_page_fails(browser, new_context):
    browser.errors = {"first": "first page is gone"}
    new_context()


def test_reports_the_first_unroute_error(browser, new_context):
    browser.errors = {"first": "first page is gone", "context": "context is gone"}
    new_context()


def test_a_context_the_test_opens_itself_is_left_alone(browser):
    browser.new_context().close()
"""

_UNROUTE = [
    "first.unroute_all(ignoreErrors)",
    "second.unroute_all(ignoreErrors)",
    "context.unroute_all(ignoreErrors)",
]
_PLAYWRIGHT_CLOSE = ["tracing.stop", "context.close"]


def test_contexts_unroute_before_they_close(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = str(Path(__file__).resolve().parents[1])
    log = pytester.path / "routes.log"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([root, os.environ.get("PYTHONPATH", "")]))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("ROUTE_LOG", str(log))
    monkeypatch.delenv("OMNIGENT_E2E_RECORD_DIR", raising=False)
    pytester.makeconftest('pytest_plugins = ["tests.e2e_ui.conftest"]\n')
    pytester.makepyfile(_JOURNEYS)

    result = pytester.runpytest_subprocess(
        "-q", "-p", "no:cacheprovider", "-p", "pytest_playwright.pytest_playwright"
    )

    # An unroute error surfaces in its own test's teardown, after every target
    # was unrouted and the context still closed; only the first error is raised.
    result.assert_outcomes(passed=5, errors=2)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at teardown of test_unroutes_the_rest_when_a_page_fails*",
            "*RuntimeError: first page is gone",
            "*ERROR at teardown of test_reports_the_first_unroute_error*",
            "*RuntimeError: first page is gone",
        ]
    )
    result.stdout.no_fnmatch_line("*RuntimeError: context is gone*")
    calls: dict[str, list[str]] = {}
    for line in log.read_text().splitlines():
        nodeid, entry = line.split("|", 1)
        calls.setdefault(nodeid.split("::")[-1], []).append(entry)
    assert calls == {
        "test_closed_at_teardown[chromium]": ["body", *_UNROUTE, *_PLAYWRIGHT_CLOSE],
        "test_closed_by_the_test[chromium]": [*_UNROUTE, *_PLAYWRIGHT_CLOSE, "body"],
        "test_unroutes_the_rest_when_a_page_fails[chromium]": [*_UNROUTE, *_PLAYWRIGHT_CLOSE],
        "test_reports_the_first_unroute_error[chromium]": [*_UNROUTE, *_PLAYWRIGHT_CLOSE],
        "test_a_context_the_test_opens_itself_is_left_alone[chromium]": ["context.close"],
    }
