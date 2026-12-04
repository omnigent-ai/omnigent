"""E2E: a space page built on the design kit takes the app's colours, in light and then in dark.

The skill's example page is published with its declarations. Its body has ``class="omni-page"`` and
its Add button is a kit primary button. The frame must show the app's own background, text and
primary-button colours in the current scheme, and switch when the viewer's scheme changes without
reloading the frame (checked with a marker the test leaves on the body).

No LLM runs. Set ``SPACE_DESIGN_SHOTS`` to a directory to save the light and dark screenshots.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import FrameLocator, Page, expect

from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR

EXAMPLE_PAGE = FRAMEWORK_SKILLS_DIR / "space" / "references" / "example-page.html"
COLLECTIONS = {
    "ideas": {
        "type": "object",
        "required": ["title"],
        "additionalProperties": False,
        "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 200}},
    }
}
SUMMARIZE = {
    "name": "summarize",
    "description": "Summarize the ideas; put the summary on the action.",
}
_UI_MS = 20_000
_SHOTS = os.environ.get("SPACE_DESIGN_SHOTS")

# The app's own colours for the probes below, read the way the app's CSS resolves them.
_APP_COLOURS = """() => {
  const read = (variable, property) => {
    const probe = document.createElement("div");
    probe.style.setProperty(property, "var(" + variable + ")");
    document.body.appendChild(probe);
    const value = getComputedStyle(probe).getPropertyValue(property);
    probe.remove();
    return value;
  };
  return {
    background: read("--background", "background-color"),
    text: read("--foreground", "color"),
    action: read("--primary-cta", "background-color"),
    onAction: read("--primary-cta-foreground", "color"),
  };
}"""


def _published_example(base: str) -> str:
    """Create a space and publish the example page with its declarations."""
    space_id = httpx.post(f"{base}/v1/spaces", json={"name": "Ideas"}, timeout=10.0).json()["id"]
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={
            "html": EXAMPLE_PAGE.read_text(),
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": COLLECTIONS,
            "actions": [SUMMARIZE],
        },
        timeout=10.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=10.0,
    )
    published.raise_for_status()
    return space_id


def _space_frame(page: Page) -> FrameLocator:
    """The space's own document, inside the host document that embeds it."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")


def _expect_app_colours(page: Page, frame: FrameLocator) -> None:
    """The frame's body and primary button use the app's colours in the scheme the app is in."""
    colours = page.evaluate(_APP_COLOURS)
    body = frame.locator("body")
    expect(body).to_have_class("omni-page", timeout=_UI_MS)
    expect(body).to_have_css("background-color", colours["background"], timeout=_UI_MS)
    expect(body).to_have_css("color", colours["text"], timeout=_UI_MS)
    add = frame.get_by_role("button", name="Add")
    expect(add).to_have_class(re.compile(r"\bomni-button--primary\b"))
    expect(add).to_have_css("background-color", colours["action"])
    expect(add).to_have_css("color", colours["onAction"])


def _shot(page: Page, name: str) -> None:
    """Save a stage screenshot when ``SPACE_DESIGN_SHOTS`` is set."""
    if _SHOTS:
        Path(_SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(_SHOTS) / f"{name}.png"))


@pytest.mark.timeout(240)
def test_the_kit_page_takes_the_app_colours_in_light_and_then_dark_without_reloading(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id = _published_example(base)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.emulate_media(color_scheme="light")
    page.goto(f"{base}/space/{space_id}")
    frame = _space_frame(page)
    expect(frame.get_by_role("button", name="Add")).to_be_visible(timeout=_UI_MS)

    _expect_app_colours(page, frame)
    _shot(page, "design_kit_light")
    # A marker only a frame that is not reloaded keeps.
    frame.locator("body").evaluate("(element) => { element.dataset.designKitMarker = 'kept'; }")

    page.emulate_media(color_scheme="dark")
    expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"), timeout=_UI_MS)
    _expect_app_colours(page, frame)
    expect(frame.locator("body")).to_have_attribute("data-design-kit-marker", "kept")
    _shot(page, "design_kit_dark")
