"""Closing a pytest-playwright context in the E2E UI suite unroutes it first."""

from __future__ import annotations

import os
from pathlib import Path
from xml.etree import ElementTree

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
    def __init__(self, pages, error=None, close_error=None):
        self.pages = pages
        self.error = error
        self.close_error = close_error
        self.tracing = FakeTracing()

    def on(self, event, callback):
        pass

    def unroute_all(self, behavior=None):
        log(f"context.unroute_all({behavior})")
        if self.error:
            raise RuntimeError(self.error)

    def close(self, **kwargs):
        log("context.close")
        if self.close_error:
            raise RuntimeError(self.close_error)


class FakeBrowser:
    # Errors the next context raises: its unroutes', by target name, and its close's.
    errors = {}

    def new_context(self, **kwargs):
        errors, self.errors = self.errors, {}
        pages = [FakePage("first", errors.get("first")), FakePage("second")]
        return FakeContext(pages, errors.get("context"), errors.get("close"))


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


@pytest.mark.parametrize(
    "errors",
    [
        {"first": "first page is gone"},
        {"context": "context is gone"},
        {"first": "first page is gone", "context": "context is gone"},
        {"first": "first page is gone", "close": "close failed"},
        {"close": "close failed"},
    ],
    ids=["page", "context", "page-and-context", "page-and-close", "close"],
)
def test_a_cleanup_step_fails(browser, new_context, errors):
    browser.errors = errors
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

    junit = pytester.path / "junit.xml"

    result = pytester.runpytest_subprocess(
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "pytest_playwright.pytest_playwright",
        f"--junitxml={junit}",
    )

    # A cleanup error surfaces in its own test's teardown, after every target
    # was unrouted and the context still closed; only the first error is raised.
    result.assert_outcomes(passed=8, errors=5)
    page_error = 'failed on teardown with "RuntimeError: first page is gone"'
    teardown_errors = {
        case.get("name"): error.get("message")
        for case in ElementTree.parse(junit).iter("testcase")
        for error in case.iter("error")
    }
    assert teardown_errors == {
        "test_a_cleanup_step_fails[chromium-page]": page_error,
        "test_a_cleanup_step_fails[chromium-context]": (
            'failed on teardown with "RuntimeError: context is gone"'
        ),
        "test_a_cleanup_step_fails[chromium-page-and-context]": page_error,
        "test_a_cleanup_step_fails[chromium-page-and-close]": page_error,
        "test_a_cleanup_step_fails[chromium-close]": (
            'failed on teardown with "RuntimeError: close failed"'
        ),
    }
    calls: dict[str, list[str]] = {}
    for line in log.read_text().splitlines():
        nodeid, entry = line.split("|", 1)
        calls.setdefault(nodeid.split("::")[-1], []).append(entry)
    assert calls == {
        "test_closed_at_teardown[chromium]": ["body", *_UNROUTE, *_PLAYWRIGHT_CLOSE],
        "test_closed_by_the_test[chromium]": [*_UNROUTE, *_PLAYWRIGHT_CLOSE, "body"],
        **{
            f"test_a_cleanup_step_fails[chromium-{case}]": [*_UNROUTE, *_PLAYWRIGHT_CLOSE]
            for case in ("page", "context", "page-and-context", "page-and-close", "close")
        },
        "test_a_context_the_test_opens_itself_is_left_alone[chromium]": ["context.close"],
    }
