"""Diagnosis only, never merged: the real test with the workspace's PR answer 3 s late."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page

from tests.e2e_ui.github.test_new_pull_request_page import (  # noqa: F401
    _no_live_github,
    test_an_empty_list_links_a_pasted_pr_in_place,
    unlinked_pull_request_session,
)


@pytest.fixture(autouse=True, params=range(4))
def _slow_answer(page: Page) -> None:
    page.add_init_script(
        """(() => {
          const real = window.fetch;
          window.fetch = async (...args) => {
            const url = String(args[0]?.url ?? args[0]);
            if (/[/]resources[/]github([?]|$)/.test(url)) {
              await new Promise((done) => setTimeout(done, 3000));
            }
            return real(...args);
          };
        })()"""
    )
