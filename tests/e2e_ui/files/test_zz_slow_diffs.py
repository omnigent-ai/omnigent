"""Diagnosis only, never merged: the real test with every diff answer 2.5 s late."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page

from tests.e2e_ui.files.test_markdown_rich_diff_layout import (  # noqa: F401
    git_session,
    test_switching_a_file_to_its_rich_diff_keeps_it_in_place,
)


@pytest.fixture(autouse=True, params=range(4))
def _slow_diffs(page: Page) -> None:
    page.add_init_script(
        """(() => {
          const real = window.fetch;
          window.fetch = async (...args) => {
            const url = String(args[0]?.url ?? args[0]);
            if (/[/]diff[/]/.test(url)) await new Promise((done) => setTimeout(done, 2500));
            return real(...args);
          };
        })()"""
    )
