"""Diagnosis only, never merged: which Link a PR button shows when, with late answers."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page

from tests.e2e_ui.github._pull_request_page_gh import take_pull_request_off_branch
from tests.e2e_ui.github.test_new_pull_request_page import (  # noqa: F401
    PullRequestSession,
    _no_live_github,
    _open_pull_request_list,
    unlinked_pull_request_session,
)

_SCRIPT = """((delays) => {
  const log = (window.__log = []);
  const note = (text) => log.push([Math.round(performance.now()), text]);
  const real = window.fetch;
  let reads = 0;
  window.fetch = async (...args) => {
    const url = String(args[0]?.url ?? args[0]);
    const watched = /resources[/]github([?]|$)|pull-requests|pull_requests|[/]prs/.test(url);
    if (!watched) return real(...args);
    const number = reads++;
    const short = url.replace(/^.*[/]v1/, '').replace(/[0-9a-f]{32}/g, 'ID');
    note(`> ${number} ${short}`);
    await new Promise((done) => setTimeout(done, delays[number % delays.length]));
    const answer = await real(...args);
    let body = '';
    try { body = (await answer.clone().text()).slice(0, 260); } catch {}
    note(`< ${number} ${answer.status} ${body}`);
    return answer;
  };
  let last = '';
  const look = () => {
    const shown = [...document.querySelectorAll('aside button, [role=complementary] button')]
      .filter((b) => (b.getAttribute('aria-label') ?? b.textContent).startsWith('Link a PR'))
      .map((b) => (b.textContent ? 'LIST' : `HEADER[${b.getAttribute('aria-label')}]`));
    const rows = document.querySelectorAll('[data-pull-request-row]').length;
    const dialog = document.querySelector('[role=dialog]') ? ' DIALOG' : '';
    const now = `${shown.join('+') || 'none'} rows=${rows}${dialog}`;
    if (now !== last) note((last = now));
  };
  new MutationObserver(look).observe(document, {
    childList: true, subtree: true, attributes: true,
  });
})"""


@pytest.mark.parametrize("delays", [[3000, 0], [6000, 0], [0, 6000], [6000, 6000]])
def test_order(
    page: Page,
    unlinked_pull_request_session: PullRequestSession,  # noqa: F811
    delays: list[int],
) -> None:
    session = unlinked_pull_request_session
    page.add_init_script(f"{_SCRIPT}({json.dumps(delays)})")
    take_pull_request_off_branch(session.gh_binary)
    sidebar = _open_pull_request_list(page, session)
    page.evaluate("window.__log.push([Math.round(performance.now()), 'TEST CLICKS NOW'])")
    sidebar.get_by_role("button", name="Link a PR", exact=True).last.click()
    page.wait_for_timeout(8000)
    lines = "\n".join(f"{at} {text}" for at, text in page.evaluate("window.__log"))
    raise AssertionError(f"ORDER {delays}\n{lines}\nEND")
