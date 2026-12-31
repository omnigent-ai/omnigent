"""Pointer travel from the landing picker's "Other..." rows into flyouts that open to the left."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import FloatRect, Locator, Page, expect

from tests.browser_ui.chat._geometry_helpers import box
from tests.browser_ui.chat.session_contract import ChatSessionContract
from tests.browser_ui.chat.test_harness_picker_availability import (
    _CLAUDE,
    _CODEX,
    _CURSOR,
    _CURSOR_AGENT_ID,
    _POLLY,
    _agent,
    _open_landing,
    _open_picker,
    _stub_picker,
)

# A laptop-sized window where neither flyout fits to the right of the picker menu.
_VIEWPORT = {"width": 1284, "height": 796}
# Radix drops the grace area 300 ms after the pointer leaves a trigger; cross well within it.
_FRAME_MS = 8
_STEPS = 15
_SECONDARY_HARNESSES = [
    _agent("ag_antigravity_e2e", "antigravity-native-ui", "Antigravity", "", "antigravity-native"),
    _agent("ag_devin_e2e", "devin-native-ui", "Devin", "", "devin-native"),
    _agent("ag_hermes_e2e", "hermes-native-ui", "Hermes", "", "hermes-native"),
    _agent("ag_kiro_e2e", "kiro-native-ui", "Kiro", "", "kiro-native"),
    _agent("ag_pi_e2e", "pi-native-ui", "Pi", "", "pi-native"),
    _agent("ag_qwen_e2e", "qwen-native-ui", "Qwen Code", "", "qwen-native"),
]
_DEBBY = _agent("ag_debby_e2e", "debby", "Debby", "Multi-agent debate", "claude-sdk")


def _settle(menu: Locator) -> None:
    menu.evaluate(
        "el => Promise.all(el.getAnimations({subtree: true}).map(a => a.finished.catch(() => {})))"
    )


def _contains(rect: FloatRect, point: tuple[float, float]) -> bool:
    return (
        rect["x"] <= point[0] <= rect["x"] + rect["width"]
        and rect["y"] <= point[1] <= rect["y"] + rect["height"]
    )


def _center(rect: FloatRect) -> tuple[float, float]:
    return rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2


def _paced_points(
    start: tuple[float, float], end: tuple[float, float]
) -> list[tuple[float, float]]:
    return [
        (
            start[0] + (end[0] - start[0]) * step / _STEPS,
            start[1] + (end[1] - start[1]) * step / _STEPS,
        )
        for step in range(1, _STEPS + 1)
    ]


@pytest.mark.parametrize(
    "trigger_test_id",
    ["new-chat-landing-harness-more", "new-chat-landing-custom-agents"],
    ids=["harnesses-other", "agents-other"],
)
def test_left_opening_other_flyout_stays_open_while_pointer_moves_to_its_items(
    page: Page, chat_session_contract: ChatSessionContract, trigger_test_id: str
) -> None:
    harnesses = (_CLAUDE, _CODEX, _CURSOR, *_SECONDARY_HARNESSES)
    _stub_picker(
        page,
        chat_session_contract,
        agents=[*harnesses, _POLLY, _DEBBY],
        configured_harnesses={agent["harness"]: True for agent in harnesses},
    )
    page.add_init_script(f"localStorage.setItem('omnigent:last-agent-id', '{_CURSOR_AGENT_ID}')")
    page.set_viewport_size(_VIEWPORT)
    _open_landing(page, chat_session_contract)
    picker = page.get_by_test_id("new-chat-landing-agent-select")
    expect(picker).to_have_attribute("aria-label", re.compile(r"^Cursor,"))
    _open_picker(page)
    root_menu = page.locator(".composer-agent-menu").first
    _settle(root_menu)

    trigger = page.get_by_test_id(trigger_test_id)
    trigger_box = box(trigger)
    is_harnesses = trigger_test_id == "new-chat-landing-harness-more"
    if is_harnesses:
        rest = (
            trigger_box["x"] + trigger_box["width"] / 2,
            trigger_box["y"] + trigger_box["height"] - 4,
        )
    else:
        rest = (trigger_box["x"] + 12, trigger_box["y"] + trigger_box["height"] / 2)
    # Arrive straight down from the row above, as a hand moving down the list does.
    approach = (rest[0], trigger_box["y"] - trigger_box["height"] / 2)
    page.mouse.move(*approach)
    for point in _paced_points(approach, rest)[2::3]:
        page.mouse.move(*point)
        page.wait_for_timeout(_FRAME_MS)

    flyout = page.locator(f'[role="menu"][aria-labelledby="{trigger.get_attribute("id")}"]')
    expect(flyout).to_be_visible()
    _settle(flyout)
    expect(flyout).to_have_attribute("data-side", "left")
    page.wait_for_timeout(300)

    if is_harnesses:
        target = flyout.get_by_role("menuitem").last
    else:
        target = flyout.get_by_test_id("new-chat-landing-create-agent")
    target_point = _center(box(target))
    path = _paced_points(rest, target_point)
    first_outside = next(point for point in path if not _contains(trigger_box, point))
    # Harnesses leaves through the row's lower edge; Agents leaves straight into its flyout.
    assert _contains(box(root_menu) if is_harnesses else box(flyout), first_outside)
    if is_harnesses:
        assert not _contains(box(flyout), first_outside), first_outside
    for point in path:
        page.mouse.move(*point)
        page.wait_for_timeout(_FRAME_MS)
    page.wait_for_timeout(500)

    expect(flyout).to_be_visible()
    expect(trigger).to_have_attribute("data-state", "open")
    expect(target).to_be_focused()
    if is_harnesses:
        name = target.locator("[data-harness-menu-choice-label]").inner_text()
        page.mouse.click(*target_point)
        expect(page.get_by_role("menu")).to_have_count(0)
        expect(picker).to_have_attribute("aria-label", re.compile(rf"^{re.escape(name)}(,|$)"))
