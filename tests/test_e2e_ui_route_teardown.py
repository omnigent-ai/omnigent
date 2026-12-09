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
    def __init__(self, pages):
        self.pages = pages
        self.tracing = FakeTracing()

    def on(self, event, callback):
        pass

    def unroute_all(self, behavior=None):
        log(f"context.unroute_all({behavior})")

    def close(self, **kwargs):
        log("context.close")


class FakeBrowser:
    page_error = None

    def new_context(self, **kwargs):
        return FakeContext([FakePage("first", self.page_error), FakePage("second")])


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


def test_closed_although_unrouting_fails(browser, new_context):
    browser.page_error = "page is gone"
    new_context()
    browser.page_error = None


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

    # The unroute error surfaces in teardown, after the context still closed.
    result.assert_outcomes(passed=4, errors=1)
    result.stdout.fnmatch_lines(["*RuntimeError: page is gone*"])
    calls: dict[str, list[str]] = {}
    for line in log.read_text().splitlines():
        nodeid, entry = line.split("|", 1)
        calls.setdefault(nodeid.split("::")[-1], []).append(entry)
    assert calls == {
        "test_closed_at_teardown[chromium]": ["body", *_UNROUTE, *_PLAYWRIGHT_CLOSE],
        "test_closed_by_the_test[chromium]": [*_UNROUTE, *_PLAYWRIGHT_CLOSE, "body"],
        "test_closed_although_unrouting_fails[chromium]": [
            "first.unroute_all(ignoreErrors)",
            *_PLAYWRIGHT_CLOSE,
        ],
        "test_a_context_the_test_opens_itself_is_left_alone[chromium]": ["context.close"],
    }
