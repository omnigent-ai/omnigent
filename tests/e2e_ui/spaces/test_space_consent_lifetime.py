"""E2E: a space's consent to see the viewer's sessions is asked again after a refusal.

The space asks the viewer once per page load before it reads their sessions
(``web/src/spaces/host/SpaceFrame.tsx``). Only Allow lasts for that page load: after
"Don't allow" or Escape the next call asks again, and a decision that takes longer
than the call's deadline is still waiting for the viewer rather than failing.

These run in a real browser across the space iframe, the host bridge and the
dialog, which the unit tests fake. No agent runs; the space only lists sessions.
"""

from __future__ import annotations

import time

from playwright.sync_api import FrameLocator, Locator, Page, expect

from tests.e2e_ui.spaces.space_setup import published_space, wait_until_sessions_access_prompt_arms

_UI_MS = 20_000
_DIALOG_TITLE = "Let this space see your sessions?"
# Longer than the SDK's default 15 s call deadline, so a deadline would have run out.
_SLOW_DECISION_S = 17

PROBE_HTML = """<!--
Declarations: capabilities ["sessions.read"]; actions []
-->
<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Consent lifetime probe</title></head>
<body class="omni-page">
<div class="omni-stack">
<h1 class="omni-title">Consent lifetime probe</h1>
<button type="button" id="watch" class="omni-button">
Show waiting sessions
</button>
<p id="consent-status" role="status">idle</p>
</div>
<script>
(async () => {
  const $ = (id) => document.getElementById(id);
  const client = await window.omnigent.connect();
  let stop = null;
  $("watch").addEventListener("click", () => {
    $("consent-status").textContent = "asking…";
    if (stop) stop();
    stop = client.sessions.onPendingInputChange((items) => {
      $("consent-status").textContent = "waiting sessions: " + items.length;
    }, (error) => {
      stop = null;
      $("consent-status").textContent = "Denied or failed: " + error.code;
    });
  });
})();
</script>
</body>
</html>
"""


def _frame(page: Page) -> FrameLocator:
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")


def _open_probe(page: Page, base: str) -> tuple[FrameLocator, Locator]:
    space_id = published_space(
        base, "Consent probe", html=PROBE_HTML, capabilities=["sessions.read"]
    )
    page.goto(f"{base}/space/{space_id}")
    frame = _frame(page)
    expect(frame.locator("#watch")).to_be_visible(timeout=_UI_MS)
    expect(frame.locator("#consent-status")).to_have_text("idle", timeout=_UI_MS)
    dialog = page.get_by_role("dialog", name=_DIALOG_TITLE)
    return frame, dialog


def test_dont_allow_holds_for_the_page_load(page: Page, spaces_server: str) -> None:
    frame, dialog = _open_probe(page, spaces_server)

    frame.locator("#watch").click()
    wait_until_sessions_access_prompt_arms(page)
    page.get_by_role("button", name="Don’t allow", exact=True).click()
    expect(frame.locator("#consent-status")).to_contain_text("PERMISSION_DENIED", timeout=_UI_MS)

    # Refused for the page load: a repeated ask is refused at once and reopens nothing.
    frame.locator("#watch").click()
    expect(frame.locator("#consent-status")).to_contain_text("PERMISSION_DENIED", timeout=_UI_MS)
    expect(dialog).to_be_hidden(timeout=_UI_MS)

    # A reload asks again on the same space.
    page.reload()
    expect(frame.locator("#watch")).to_be_visible(timeout=_UI_MS)
    expect(frame.locator("#consent-status")).to_have_text("idle", timeout=_UI_MS)
    frame.locator("#watch").click()
    wait_until_sessions_access_prompt_arms(page)
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.locator("#consent-status")).to_have_text("waiting sessions: 0", timeout=_UI_MS)


def test_escape_and_not_now_ask_again_on_the_next_click(page: Page, spaces_server: str) -> None:
    frame, dialog = _open_probe(page, spaces_server)
    decline = page.get_by_role("button", name="Don’t allow", exact=True)

    frame.locator("#watch").click()
    wait_until_sessions_access_prompt_arms(page)
    # Escape means "Not now", so the next click asks again.
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden(timeout=_UI_MS)
    frame.locator("#watch").click()
    expect(dialog).to_be_visible(timeout=_UI_MS)
    expect(decline).to_be_focused(timeout=_UI_MS)

    wait_until_sessions_access_prompt_arms(page)
    # The same for the close button, labelled "Not now". The next click comes while the dialog is
    # still closing: it must still take focus.
    page.get_by_role("button", name="Not now", exact=True).click()
    frame.locator("#watch").click()
    expect(dialog).to_be_visible(timeout=_UI_MS)
    expect(decline).to_be_focused(timeout=_UI_MS)

    wait_until_sessions_access_prompt_arms(page)
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.locator("#consent-status")).to_have_text("waiting sessions: 0", timeout=_UI_MS)


def test_slow_decision_is_not_cut_off_by_a_deadline(page: Page, spaces_server: str) -> None:
    frame, dialog = _open_probe(page, spaces_server)

    frame.locator("#watch").click()
    expect(dialog).to_be_visible(timeout=_UI_MS)
    time.sleep(_SLOW_DECISION_S)
    # Still waiting for the viewer: no deadline has failed the read while the dialog is open.
    expect(frame.locator("#consent-status")).to_have_text("asking…")
    expect(dialog).to_be_visible()

    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.locator("#consent-status")).to_have_text("waiting sessions: 0", timeout=_UI_MS)
