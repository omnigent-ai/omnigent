"""Entry points for the session's linked pull requests."""

from playwright.sync_api import Page


def open_session_pull_requests(page: Page, *, mobile: bool) -> None:
    if mobile:
        # Not the menu shown until the conversation loads: that one closes when this replaces it.
        page.get_by_test_id("header-conversation-actions").click()
        page.get_by_role("menuitem", name="Pull Requests", exact=True).click()
    else:
        page.get_by_test_id("composer-pr-link").click()
