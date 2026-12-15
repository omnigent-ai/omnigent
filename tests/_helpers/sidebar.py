"""Sidebar locators shared by browser-contract and server-backed UI tests."""

from playwright.sync_api import Locator, Page


def session_actions_panel(page: Page) -> Locator:
    """Exclude a previous row's panel while its closing animation finishes."""
    return page.locator('[data-testid="session-actions-panel"][data-state="open"]')
