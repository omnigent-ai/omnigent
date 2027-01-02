"""Browser-only contract for composer, transcript, and responsive chat geometry."""

from __future__ import annotations

import re
from itertools import pairwise

import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.polling import poll_until
from tests.browser_ui.chat._geometry_helpers import (
    DESKTOP,
    GEOMETRY_PROBE,
    PHONE,
    TABLET,
    TOLERANCE,
    append_output_during_composer_reflow,
    append_streamed_output,
    assert_no_overlap,
    assert_primitive_inset,
    assert_row_grid,
    assert_same_vertical_center,
    assert_symmetric_insets,
    assert_within_viewport,
    border_left_px,
    box,
    drag_thumb_with_mouse,
    drag_thumb_with_touch,
    native_touch_emulation,
    open_landing,
    open_live,
    park_at_bottom,
    right_inset,
    scroll_state,
    scroll_to_distance_from_bottom,
    scroll_with_native_touch,
    seed_items,
    seed_long_transcript,
    settled_geometry,
    tag_scroller,
)
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    list_payload,
    message_item,
    model_option,
)


def _settle_menu(menu: Locator) -> None:
    """Wait for a menu's open animation (and its rows') to finish before measuring."""
    menu.evaluate(
        "el => Promise.all(el.getAnimations({subtree: true}).map(a => a.finished.catch(() => {})))"
    )


def _surface(page: Page, chat: ChatSessionContract, name: str, viewport: dict[str, int]) -> None:
    if name == "landing":
        open_landing(page, chat, viewport)
    else:
        open_live(page, chat, viewport)


def _input(page: Page, surface: str):
    if surface == "landing":
        return page.get_by_test_id("new-chat-landing-input")
    return page.get_by_label("Message the agent")


def _action_row(page: Page, surface: str):
    if surface == "landing":
        return page.get_by_test_id("new-chat-landing-actions")
    return page.get_by_test_id("composer-action-row")


def _submit(page: Page, surface: str):
    if surface == "landing":
        return page.get_by_test_id("new-chat-landing-submit")
    return page.get_by_role("button", name="Send", exact=True)


def _attach(page: Page, names: list[str]) -> None:
    page.locator('input[type="file"]').first.set_input_files(
        [
            {
                "name": name,
                "mimeType": "video/x-msvideo" if name.endswith(".avi") else "text/plain",
                "buffer": b"geometry",
            }
            for name in names
        ]
    )


def _agents(*, skills: bool = False, picker_navigation: bool = False) -> list[dict]:
    rows = []
    for agent_id, name, display, harness in [
        ("browser-chat-agent", "browser-chat-agent", "Browser agent", "claude-native"),
        ("browser-codex-agent", "browser-codex-agent", "Codex", "codex-native"),
        (
            "browser-opencode-agent" if picker_navigation else "browser-gemini-agent",
            "browser-opencode-agent" if picker_navigation else "browser-gemini-agent",
            "OpenCode" if picker_navigation else "Gemini",
            "opencode-native" if picker_navigation else "gemini-cli",
        ),
    ]:
        rows.append(
            {
                "id": agent_id,
                "name": name,
                "display_name": display,
                "description": f"{display} agent",
                "harness": harness,
                "skills": (
                    [
                        {"name": "review-pr", "description": "Review a pull request"},
                        {"name": "cross-review", "description": "Cross-vendor review"},
                        {"name": "deslop", "description": "Remove AI slop"},
                    ]
                    if skills and agent_id == "browser-chat-agent"
                    else []
                ),
                "mcp_servers": [],
                "policies": [],
                "terminals": [],
            }
        )
    if picker_navigation:
        rows.append(
            {
                "id": "browser-custom-agent",
                "name": "custom-e2e",
                "display_name": "Custom E2E",
                "description": "Custom agent for picker geometry",
                "harness": "claude-sdk",
                "skills": [],
                "mcp_servers": [],
                "policies": [],
                "terminals": [],
                "builtin": False,
            }
        )
    return rows


@pytest.mark.parametrize("viewport", [PHONE, TABLET, DESKTOP], ids=["phone", "tablet", "desktop"])
@pytest.mark.parametrize(
    "touch",
    [False, pytest.param(True, marks=pytest.mark.browser_context_args(has_touch=True))],
    ids=["mouse", "touch"],
)
def test_landing_and_live_cards_share_the_geometry_contract(
    page: Page,
    chat_session_contract: ChatSessionContract,
    viewport: dict[str, int],
    touch: bool,
) -> None:
    """Both composer surfaces remain centered, bounded, and aligned at every breakpoint."""
    chat = chat_session_contract
    widths = []
    for surface in ("landing", "live"):
        _surface(page, chat, surface, viewport)
        card_locator = page.locator("[data-composer-card]")
        if viewport["width"] < 1181:
            expect(card_locator).to_have_attribute("data-mobile-composer", "collapsed")
        card = box(card_locator)
        container = box(card_locator.locator(".."))
        assert_symmetric_insets(card, container)
        assert_within_viewport(card, viewport["width"])
        assert_within_viewport(box(_action_row(page, surface)), viewport["width"])
        assert_within_viewport(box(_submit(page, surface)), viewport["width"])
        assert document_width(page) <= viewport["width"]
        submit = box(_submit(page, surface))
        mobile_layout = viewport["width"] < 1181
        if mobile_layout:
            assert submit["width"] >= 44 and submit["height"] >= 44
        else:
            assert submit["height"] < 44
        attach = page.get_by_test_id(
            "new-chat-landing-attach" if surface == "landing" else "composer-attach"
        )
        assert_no_overlap(box(attach), submit)
        attach.click()
        menu = page.get_by_role("menu", name="Add", exact=True)
        expect(menu).to_be_visible()
        _settle_menu(menu)
        assert_within_viewport(box(menu), viewport["width"])
        if mobile_layout:
            for row in menu.get_by_role("menuitem").all():
                bounds = box(row)
                assert bounds["width"] >= 44 and bounds["height"] >= 44
        page.keyboard.press("Escape")
        widths.append(card["width"])
    if viewport == DESKTOP:
        assert widths[0] == pytest.approx(widths[1], abs=TOLERANCE)


def document_width(page: Page) -> int:
    return page.evaluate("() => document.documentElement.scrollWidth")


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_content_and_action_controls_follow_shared_inset_lines(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    chat = chat_session_contract
    if surface == "landing":
        chat.harness = "claude-native"
    _surface(page, chat, surface, DESKTOP)
    _attach(page, ["alpha.txt", "clip.avi"])
    card = box(page.locator("[data-composer-card]"))
    input_box = box(_input(page, surface))
    chip = box(page.get_by_role("button", name="Remove alpha.txt").locator(".."))
    if surface == "landing":
        error = box(page.get_by_test_id("new-chat-landing-attachment-error"))
        leading = box(page.get_by_test_id("new-chat-landing-attach"))
        controls = [
            leading,
            box(page.get_by_test_id("new-chat-landing-permission-chip")),
            box(page.get_by_test_id("new-chat-landing-agent-select")),
            box(_submit(page, surface)),
        ]
    else:
        error = box(page.get_by_text(re.compile("can't be attached")))
        leading = box(page.get_by_test_id("composer-attach"))
        controls = [
            leading,
            box(page.get_by_test_id("composer-config-gear")),
            box(_submit(page, surface)),
        ]
    expected_left = input_box["x"] - card["x"]
    assert_primitive_inset(expected_left, border_left_px(page.locator("[data-composer-card]")))
    assert chip["x"] - card["x"] == pytest.approx(expected_left, abs=TOLERANCE)
    assert error["x"] - card["x"] == pytest.approx(expected_left, abs=TOLERANCE)
    assert leading["x"] - card["x"] == pytest.approx(expected_left, abs=TOLERANCE)
    assert right_inset(card, box(_submit(page, surface))) == pytest.approx(
        right_inset(card, input_box), abs=TOLERANCE
    )
    for left, right in pairwise(controls):
        assert_same_vertical_center(left, right)
        assert_no_overlap(left, right)


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_long_draft_keeps_submit_visible_above_phone_keyboard(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    """A capped draft scrolls inside the input while Send stays on screen."""
    # The iOS shell sizes the app to the area above the docked keyboard.
    viewport = {"width": 390, "height": 420}
    _surface(page, chat_session_contract, surface, viewport)
    _input(page, surface).fill("Lorem ipsum dolor sit amet " * 60)
    submit = box(_submit(page, surface))
    assert submit["y"] >= -TOLERANCE
    assert submit["y"] + submit["height"] <= viewport["height"] + TOLERANCE


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_label_collapse_preserves_submit_geometry(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    chat = chat_session_contract
    if surface == "live":
        chat.set_catalog(
            harness="claude-native",
            models=[
                model_option(
                    "opus[1m]",
                    model="claude-opus-4-8[1m]",
                    display_name="Opus 4.8 (1M context)",
                    is_default=True,
                )
            ],
            selected_model="opus[1m]",
        )
    _surface(page, chat, surface, DESKTOP)
    card_locator = page.locator("[data-composer-card]")
    expanded_inset = right_inset(box(card_locator), box(_submit(page, surface)))
    assert expanded_inset == pytest.approx(13, abs=TOLERANCE)
    # Mobile keeps an 8px action inset inside its 16px screen gutters.
    page.set_viewport_size({"width": 320, "height": PHONE["height"]})
    expect(_action_row(page, surface)).to_have_attribute("data-labels", "collapsed")
    collapsed_inset = right_inset(box(card_locator), box(_submit(page, surface)))
    assert collapsed_inset == pytest.approx(8, abs=TOLERANCE)
    leading = (
        page.get_by_test_id("new-chat-landing-attach")
        if surface == "landing"
        else page.get_by_test_id("composer-attach")
    )
    assert_same_vertical_center(box(leading), box(_submit(page, surface)))


@pytest.mark.parametrize(
    ("native_kind", "viewport", "touch"),
    [
        pytest.param(
            "android",
            {"width": 360, "height": 800},
            True,
            id="android-bridge-chromium-touch-360",
            marks=pytest.mark.browser_context_args(has_touch=True, is_mobile=True),
        ),
        pytest.param(
            "ios",
            {"width": 402, "height": 874},
            True,
            id="ios-bridge-chromium-touch-402",
            marks=pytest.mark.browser_context_args(has_touch=True, is_mobile=True),
        ),
        pytest.param(
            None,
            {"width": 360, "height": 800},
            True,
            id="browser-touch-360",
            marks=pytest.mark.browser_context_args(has_touch=True, is_mobile=True),
        ),
        pytest.param("ios", {"width": 402, "height": 874}, False, id="ios-bridge-mouse-402"),
        pytest.param(None, {"width": 360, "height": 800}, False, id="browser-mouse-360"),
        pytest.param(None, DESKTOP, False, id="desktop-mouse-keyboard"),
    ],
)
def test_live_primary_actions_and_stop_remain_reachable(
    page: Page,
    chat_session_contract: ChatSessionContract,
    native_kind: str | None,
    viewport: dict[str, int],
    touch: bool,
) -> None:
    """Touch/native target growth preserves hit areas and Stop through active-turn reflow."""
    chat = chat_session_contract
    enlarged = bool(native_kind) or touch
    compact_size = 32 if viewport["width"] < 768 else 28
    if native_kind:
        page.add_init_script(f"window.omnigentNative = {{kind: '{native_kind}'}};")
    chat.set_catalog(
        harness="claude-native",
        models=[model_option("databricks-claude-fable-5-extended-thinking", is_default=True)],
        selected_model="databricks-claude-fable-5-extended-thinking",
    )
    chat.update_session(
        labels={"omnigent.wrapper": "claude-code-native-ui"}, reasoning_effort="xhigh"
    )
    page.emulate_media(color_scheme="light")
    open_live(page, chat, viewport)
    page.evaluate("() => document.fonts.ready")
    if native_kind:
        expect(page.locator("html")).to_have_attribute("data-mobile-app", "true")
    else:
        expect(page.locator("html")).not_to_have_attribute("data-mobile-app", "true")
    assert page.evaluate("matchMedia('(pointer: coarse)').matches") == touch
    assert page.evaluate("matchMedia('(hover: none)').matches") == touch
    if viewport["width"] < 768:
        expect(_action_row(page, "live")).to_have_attribute("data-labels", "collapsed")
    page.get_by_label("Message the agent").fill("Keep the primary actions reachable")

    def assert_action(control: Locator) -> None:
        expect(control).to_be_visible()
        expect(control).to_be_enabled()
        bounds = box(control)
        assert_within_viewport(bounds, viewport["width"])
        assert bounds["y"] >= -TOLERANCE
        assert bounds["y"] + bounds["height"] <= viewport["height"] + TOLERANCE
        if enlarged:
            assert bounds["width"] >= 44 and bounds["height"] >= 44, (
                f"{control}: expected >=44x44 CSS px, observed {bounds}"
            )
        assert control.evaluate("""element => {
            const r = element.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            return [[x, y], [r.left + 2, y], [r.right - 2, y],
                [x, r.top + 2], [x, r.bottom - 2]].every(([px, py]) =>
                    element.contains(document.elementFromPoint(px, py)));
        }"""), f"{control}: another element owns part of the hit area"

    add = page.get_by_role("button", name="Add", exact=True)
    permission = page.get_by_test_id("composer-permission-chip")
    model = page.get_by_test_id("composer-config-gear")
    send = page.get_by_role("button", name="Send", exact=True)
    if not enlarged:
        for control in (add, permission, model, send):
            bounds = box(control)
            assert bounds["height"] == pytest.approx(compact_size, abs=TOLERANCE)
            if control is add or control is send:
                assert bounds["width"] == pytest.approx(compact_size, abs=TOLERANCE)
    for control in (add, permission, model, send):
        assert_action(control)
    if touch:
        add.tap(position={"x": box(add)["width"] / 2, "y": box(add)["height"] - 3})
    else:
        add.focus()
        add.press("Enter")
    menu = page.get_by_test_id("composer-add-menu")
    expect(menu).to_be_visible()
    _settle_menu(menu)
    for row in (
        menu.get_by_role("menuitem", name="Files and images", exact=True),
        page.get_by_test_id("composer-side-chat-action"),
    ):
        row.scroll_into_view_if_needed()
        assert_action(row)
    menu.press("Escape")
    expect(menu).not_to_be_visible()
    expect(add).to_be_focused()
    if not touch:
        for trigger, menu_id in (
            (permission, "composer-permission-menu"),
            (model, "composer-agent-menu"),
        ):
            trigger.focus()
            trigger.press("Enter")
            popup = page.get_by_test_id(menu_id)
            expect(popup).to_be_visible()
            popup.press("Escape")
            expect(popup).not_to_be_visible()
            expect(trigger).to_be_focused()

    page.get_by_label("Message the agent").fill("")
    chat.emit_busy("touch-target-turn")
    stop = page.get_by_role("button", name="Interrupt", exact=True)
    expect(stop).to_be_visible()
    for control in (add, permission, model, stop):
        assert_action(control)
        if not enlarged:
            assert box(control)["height"] == pytest.approx(compact_size, abs=TOLERANCE)
    if not enlarged:
        assert box(stop)["width"] == pytest.approx(compact_size, abs=TOLERANCE)
    for other in (add, permission, model):
        assert_no_overlap(box(other), box(stop))
    with page.expect_response(
        lambda response: (
            response.url.endswith(f"/{chat.session_id}/events")
            and response.request.method == "POST"
        )
    ):
        if touch:
            stop.tap(position={"x": box(stop)["width"] / 2, "y": box(stop)["height"] - 3})
        elif viewport == DESKTOP:
            stop.press("Enter")
        else:
            stop.click()
    assert len(chat.event_posts) == 1
    assert chat.event_posts[0]["body"]["type"] == "interrupt"


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_attachment_chips_follow_the_row_grid(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    chat = chat_session_contract
    _surface(page, chat, surface, DESKTOP)
    if surface == "live":
        rail = page.get_by_role("complementary", name="Workspace")
        if rail.is_visible():
            page.keyboard.press("Control+Alt+BracketRight")
            expect(rail).not_to_be_visible()
    names = [f"notes-{index:02}.md" for index in range(37)]
    _attach(page, names)
    chips = [
        box(page.get_by_role("button", name=f"Remove {name}").locator("..")) for name in names[:3]
    ]
    for chip in chips[1:]:
        assert chip["height"] == pytest.approx(chips[0]["height"], abs=TOLERANCE)
        assert_same_vertical_center(chips[0], chip)
    gaps = [
        chips[index + 1]["x"] - chips[index]["x"] - chips[index]["width"] for index in range(2)
    ]
    assert gaps[0] == pytest.approx(gaps[1], abs=TOLERANCE)
    assert chips[0]["x"] == pytest.approx(box(_input(page, surface))["x"], abs=TOLERANCE)
    for control in (_input(page, surface), _submit(page, surface)):
        bounds = box(control)
        assert bounds["y"] >= -TOLERANCE, bounds
        assert bounds["y"] + bounds["height"] <= DESKTOP["height"] + TOLERANCE, bounds
    if surface == "live":
        transcript = box(page.locator('[role="log"]'))
        visible = min(transcript["y"] + transcript["height"], DESKTOP["height"]) - max(
            transcript["y"], 0
        )
        assert visible >= DESKTOP["height"] / 4, transcript
    first_remove = page.get_by_role("button", name=f"Remove {names[0]}")
    expect(first_remove).to_be_in_viewport(ratio=1)
    tray = first_remove.locator("../..")
    last_remove = page.get_by_role("button", name=f"Remove {names[-1]}")
    expect(last_remove).not_to_be_in_viewport()
    tray.hover()
    page.mouse.wheel(0, 1000)
    expect(last_remove).to_be_in_viewport(ratio=1)


def test_wrapped_attachment_rows_keep_the_grid(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    open_live(page, chat, DESKTOP)
    workspace = page.get_by_role("complementary", name="Workspace")
    if not workspace.is_visible():
        page.get_by_role("button", name="Expand right panel").click()
        expect(workspace).to_be_visible()
    workspace.evaluate(
        "el => Promise.all(el.getAnimations().map(animation => animation.finished))"
    )
    names = [
        "quarterly-planning-notes.txt",
        "customer-feedback-export.csv",
        "incident-review-minutes.md",
        "onboarding-checklist-draft.txt",
        "competitive-analysis-sheet.csv",
        "roadmap-brainstorm-doc.md",
    ]
    _attach(page, names)
    chips = sorted(
        [box(page.get_by_role("button", name=f"Remove {name}").locator("..")) for name in names],
        key=lambda value: (value["y"], value["x"]),
    )
    lines: list[list[dict]] = []
    for chip in chips:
        if lines and abs(chip["y"] - lines[-1][0]["y"]) <= TOLERANCE:
            lines[-1].append(chip)
        else:
            lines.append([chip])
    assert len(lines) >= 2
    for line in lines:
        for chip in line[1:]:
            assert_same_vertical_center(line[0], chip)
    assert lines[0][0]["x"] == pytest.approx(
        box(page.get_by_label("Message the agent"))["x"], abs=TOLERANCE
    )
    assert all(line[0]["x"] == pytest.approx(lines[0][0]["x"], abs=TOLERANCE) for line in lines)
    for above, below in pairwise(lines):
        assert above[0]["y"] + above[0]["height"] - below[0]["y"] <= TOLERANCE


def _register_agents(
    chat: ChatSessionContract, *, skills: bool = False, picker_navigation: bool = False
) -> None:
    chat.contract.json(
        "/v1/agents", list_payload(_agents(skills=skills, picker_navigation=picker_navigation))
    )


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_slash_rows_follow_the_row_grid(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    chat = chat_session_contract
    _register_agents(chat, skills=True)
    chat.harness = "claude-native"
    _surface(page, chat, surface, DESKTOP)
    input_locator = _input(page, surface)
    input_locator.click()
    input_locator.press_sequentially("/")
    rows = page.locator("[data-testid^='slash-menu-item-']")
    expect(rows.first).to_be_visible()
    boxes = [box(rows.nth(index)) for index in range(min(rows.count(), 3))]
    assert len(boxes) >= 2
    assert_row_grid(boxes)
    hovered = rows.nth(1)
    hovered.hover()
    assert hovered.evaluate("el => getComputedStyle(el).backgroundColor") not in {
        "rgba(0, 0, 0, 0)",
        "transparent",
    }
    panel = box(hovered.locator("xpath=../.."))
    row = box(hovered)
    menu_chrome = border_left_px(hovered.locator("xpath=../..")) + 8
    left = row["x"] - panel["x"] - menu_chrome
    right = panel["x"] + panel["width"] - menu_chrome - row["x"] - row["width"]
    assert left == pytest.approx(right, abs=TOLERANCE)


def test_mention_tokens_overlay_the_textarea_text(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    chat.harness = "claude-native"
    names = ["alpha.md", "beta.md", "gamma.md"]
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/environments/default",
        {"metadata": {"root": "/workspace"}},
    )
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/environments/default/changes",
        list_payload([]),
    )
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/environments/default/filesystem",
        {
            "available": True,
            "data": [
                {"path": name, "name": name, "type": "file", "bytes": 10, "modified_at": None}
                for name in names
            ],
            "has_more": False,
        },
    )
    open_live(page, chat, DESKTOP)
    composer = page.get_by_label("Message the agent")
    for name in names:
        composer.press_sequentially("@")
        option = page.get_by_role("option", name=re.compile(name))
        expect(option).to_be_visible()
        option.get_by_role("button", name=name).click()
    # Picked files are inline tokens; the mirror that paints them as pills must
    # sit exactly over the textarea so each pill covers its own glyphs.
    expect(composer).to_have_value("@alpha.md @beta.md @gamma.md ")
    tokens = page.get_by_test_id("composer-mention-token")
    expect(tokens).to_have_count(len(names))
    pills = [box(tokens.nth(index)) for index in range(len(names))]
    for pill in pills[1:]:
        assert pill["height"] == pytest.approx(pills[0]["height"], abs=TOLERANCE)
        assert_same_vertical_center(pills[0], pill)
    # The first token starts the text, so its pill starts where the textarea's
    # text does; the mirror is pinned to the textarea's top and height.
    field = box(composer)
    assert pills[0]["x"] == pytest.approx(field["x"], abs=TOLERANCE)
    mirror = box(page.get_by_test_id("composer-highlight-overlay"))
    for edge in ("y", "height"):
        assert mirror[edge] == pytest.approx(field[edge], abs=TOLERANCE)


_QUOTED_PASSAGE = " ".join(
    f"Passage sentence {index} runs long enough to truncate in the quote card."
    for index in range(4)
)
# The card is whichever element paints the quote's left accent border.
_REPLY_QUOTE_PARTS = """row => {
    const rect = element => {
        const {x, y, width, height} = element.getBoundingClientRect();
        return {x, y, width, height};
    };
    const card = [row, ...row.querySelectorAll('*')].find(
        element => parseFloat(getComputedStyle(element).borderLeftWidth) > 0);
    return {
        card: rect(card),
        preview: rect(row.querySelector('blockquote span')),
        remove: rect(row.querySelector('[aria-label="Remove quote"]')),
    };
}"""


@pytest.mark.parametrize("engine", ["textarea", "codemirror"])
def test_reply_quote_dismiss_sits_centered_inside_its_card(
    page: Page,
    chat_session_contract: ChatSessionContract,
    engine: str,
) -> None:
    chat = chat_session_contract
    seed_items(
        chat,
        [
            message_item("quote-assistant", "assistant", _QUOTED_PASSAGE, response_id="quote"),
            message_item("quote-user", "user", "Share a passage", response_id="quote"),
        ],
    )
    if engine == "codemirror":
        chat.contract.json(
            "/v1/info", {"single_user": True, "features": {"chat_composer_codemirror": True}}
        )
    open_live(page, chat, DESKTOP)
    if engine == "codemirror":
        expect(page.get_by_label("Message the agent")).to_have_class(
            re.compile(r"\bcm-content\b"), timeout=30_000
        )
    passage = page.locator('[data-role="assistant"]').get_by_text(_QUOTED_PASSAGE, exact=True)
    passage.evaluate(
        """element => {
            const range = document.createRange();
            range.selectNodeContents(element);
            window.getSelection().removeAllRanges();
            window.getSelection().addRange(range);
            document.dispatchEvent(new Event("selectionchange"));
        }"""
    )
    page.get_by_role("button", name="Reply", exact=True).click()
    quote = page.get_by_test_id("composer-reply-quote")
    expect(quote).to_have_count(1)
    expect(quote.get_by_role("button", name="Remove quote")).to_be_visible()
    parts = quote.evaluate(_REPLY_QUOTE_PARTS)
    card, remove = parts["card"], parts["remove"]
    assert card["x"] <= remove["x"], parts
    assert right_inset(card, remove) >= 0, parts
    assert_same_vertical_center(card, remove)
    assert_no_overlap(parts["preview"], remove)


@pytest.mark.parametrize("surface", ["landing", "live"])
@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_picker_rows_follow_the_row_grid(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
    viewport: dict[str, int],
) -> None:
    chat = chat_session_contract
    _register_agents(chat, picker_navigation=surface == "landing")
    if surface == "landing":
        chat.contract.json(
            "/v1/info",
            {
                "accounts_enabled": False,
                "single_user": True,
                "needs_setup": False,
                "smart_routing_enabled": True,
                "smart_routing_sources": {"external": True, "oss": False},
            },
        )
        chat.contract.json(
            "/v1/hosts",
            {
                "hosts": [
                    {
                        "host_id": chat.host_id,
                        "name": "Browser host",
                        "owner": "local",
                        "status": "online",
                        "configured_harnesses": {
                            "claude-native": True,
                            "codex-native": True,
                        },
                    }
                ]
            },
        )
    chat.set_catalog(
        harness="claude-native",
        models=[
            model_option("sonnet", model="claude-sonnet-5", display_name="Sonnet 5"),
            model_option(
                "opus[1m]",
                model="claude-opus-4-8[1m]",
                display_name="Opus 4.8 (1M context)",
                is_default=True,
            ),
            model_option("haiku", model="claude-haiku-4-5", display_name="Haiku 4.5"),
        ],
        selected_model="opus[1m]",
    )
    chat.update_session(
        labels={"omnigent.wrapper": "claude-code-native-ui"}, reasoning_effort="medium"
    )
    _surface(page, chat, surface, viewport)
    if surface == "landing":
        page.get_by_test_id("new-chat-landing-agent-select").click()
        rows = page.locator(".composer-agent-menu .composer-agent-row")
        expect(rows.first).to_be_visible()
        _settle_menu(page.locator(".composer-agent-menu").first)
        values = [box(rows.nth(index)) for index in range(min(rows.count(), 3))]
        assert len(values) >= 2
        assert_row_grid(values)
        icons = [box(rows.nth(index).locator("img, svg").first) for index in range(2)]
        labels = [box(rows.nth(index).locator("span.truncate").first) for index in range(2)]
        summaries = [
            box(rows.nth(index).locator("[data-testid*='agent-summary-']")) for index in range(2)
        ]
        assert icons[0]["x"] == pytest.approx(icons[1]["x"], abs=TOLERANCE)
        assert labels[0]["x"] == pytest.approx(labels[1]["x"], abs=TOLERANCE)
        assert summaries[0]["x"] + summaries[0]["width"] == pytest.approx(
            summaries[1]["x"] + summaries[1]["width"], abs=TOLERANCE
        )
    else:
        # Model rows share a grid, with the effort stops arranged horizontally below.
        page.get_by_test_id("composer-config-gear").click()
        page.get_by_test_id("composer-agent-edit").click()
        submenu = page.get_by_test_id("composer-agent-config-menu")
        expect(submenu).to_be_visible()
        # The phone layout swaps the submenu in as a page of the menu itself, so
        # settle the menu root as well as the desktop sub-content portal.
        _settle_menu(page.locator(".composer-agent-menu").first)
        _settle_menu(submenu)
        model_rows = submenu.get_by_test_id("composer-agent-models").get_by_role(
            "menuitemcheckbox"
        )
        model_boxes = [box(model_rows.nth(index)) for index in range(model_rows.count())]
        assert len(model_boxes) >= 2
        assert_row_grid(model_boxes)
        efforts = submenu.get_by_test_id("composer-agent-efforts")
        thumb = efforts.get_by_role("slider")
        expect(thumb).to_be_in_viewport()
        expect(thumb).to_have_attribute("aria-valuetext", "Medium")
        fill = box(efforts.locator('[data-slot="effort-fill"]'))
        handle = box(thumb)
        assert fill["x"] + fill["width"] == pytest.approx(handle["x"] + handle["width"] / 2, abs=1)
        stops = [box(stop) for stop in efforts.get_by_role("menuitemcheckbox").all()]
        assert len(stops) >= 2
        if viewport == PHONE:
            rail = box(efforts.locator(".composer-effort-slider"))
            for target in [rail, *stops]:
                assert target["width"] >= 44 and target["height"] >= 44
            selected_stop = box(efforts.get_by_role("menuitemcheckbox", checked=True))
            assert selected_stop["x"] + selected_stop["width"] / 2 == pytest.approx(
                handle["x"] + handle["width"] / 2, abs=1
            )
        for left, right in pairwise(stops):
            assert right["x"] > left["x"]
            assert right["y"] == pytest.approx(left["y"], abs=TOLERANCE)
    if surface == "landing":
        menu = page.locator(".composer-agent-menu").first
        smart_routing = page.get_by_test_id("new-chat-landing-harness-smart-routing")
        expect(smart_routing).to_be_visible()
        headers = menu.locator("[data-harness-menu-section-label]")
        expect(headers).to_have_count(2)
        navigation_rows = [
            page.get_by_test_id("new-chat-landing-harness-more"),
            page.get_by_test_id("new-chat-landing-custom-agents"),
        ]
        navigation_labels = [
            row.locator("[data-harness-menu-navigation-label]") for row in navigation_rows
        ]
        navigation_chevrons = [row.locator("svg") for row in navigation_rows]
        for header_text, row, label, chevron in zip(
            ("Harnesses", "Agents"),
            navigation_rows,
            navigation_labels,
            navigation_chevrons,
            strict=True,
        ):
            expect(row).to_be_visible()
            expect(chevron).to_have_count(1)
            header = headers.filter(has_text=header_text)
            header_text_x = header.evaluate(
                "el => el.getBoundingClientRect().x + parseFloat(getComputedStyle(el).paddingLeft)"
            )
            label_text_x = label.evaluate(
                "el => el.getBoundingClientRect().x + parseFloat(getComputedStyle(el).paddingLeft)"
            )
            assert label_text_x == pytest.approx(header_text_x, abs=TOLERANCE)
            assert_same_vertical_center(box(row), box(label))
            assert_same_vertical_center(box(row), box(chevron))

        navigation_boxes = [box(row) for row in navigation_rows]
        assert navigation_boxes[0]["height"] == pytest.approx(
            navigation_boxes[1]["height"], abs=TOLERANCE
        )
        assert navigation_boxes[0]["height"] == pytest.approx(values[0]["height"], abs=TOLERANCE)
        assert box(navigation_chevrons[0])["x"] == pytest.approx(
            box(navigation_chevrons[1])["x"], abs=TOLERANCE
        )

        choice_labels = menu.locator("[data-harness-menu-choice-label]")
        assert choice_labels.count() >= 3
        choice_xs = [box(choice_labels.nth(index))["x"] for index in range(choice_labels.count())]
        assert max(choice_xs) - min(choice_xs) <= TOLERANCE
        assert choice_xs[0] - box(navigation_labels[0])["x"] > TOLERANCE


def test_model_flyout_stays_inside_the_chat_beside_the_workspace(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    chat.set_catalog(
        harness="claude-native",
        models=[model_option("sonnet", display_name="Sonnet 5", is_default=True)],
        selected_model="sonnet",
    )
    chat.update_session(labels={"omnigent.wrapper": "claude-code-native-ui"})
    open_live(page, chat, DESKTOP)
    page.get_by_role("button", name="Expand right panel").click()
    workspace = page.get_by_role("complementary", name="Workspace")
    expect(workspace).to_be_visible()
    workspace.evaluate(
        "el => Promise.all(el.getAnimations().map(animation => animation.finished))"
    )
    page.get_by_test_id("composer-config-gear").click()
    page.get_by_test_id("composer-agent-edit").click()
    flyout_menu = page.get_by_test_id("composer-agent-config-menu")
    expect(flyout_menu).to_be_visible()
    _settle_menu(flyout_menu)
    chat_pane = box(page.get_by_role("main"))
    picker = box(page.locator(".composer-agent-menu:not(.composer-agent-config-menu)"))
    flyout = box(flyout_menu)
    rail_left = box(workspace)["x"]
    # The flyout fits on neither side of the picker inside this pane.
    assert picker["x"] + picker["width"] + flyout["width"] > rail_left
    assert picker["x"] - flyout["width"] < chat_pane["x"]
    assert flyout["x"] >= chat_pane["x"] - TOLERANCE
    pane_right = min(rail_left, chat_pane["x"] + chat_pane["width"])
    assert flyout["x"] + flyout["width"] <= pane_right + TOLERANCE


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_workspace_tray_aligns_with_the_card(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    chat = chat_session_contract
    _surface(page, chat, surface, DESKTOP)
    if surface == "landing":
        tray = page.get_by_test_id("new-chat-landing-workspace-controls")
        chip = page.get_by_test_id("new-chat-landing-workspace-chip")
    else:
        tray = page.get_by_test_id("composer-workspace-controls")
        chip = page.get_by_test_id("composer-workspace-dir")
    tray_box = box(tray)
    card = box(page.locator("[data-composer-card]"))
    input_box = box(_input(page, surface))
    expected = input_box["x"] - card["x"]
    assert tray_box["x"] - card["x"] == pytest.approx(12, abs=TOLERANCE)
    assert right_inset(card, tray_box) == pytest.approx(12, abs=TOLERANCE)
    compact_inset = tray.evaluate(
        "el => parseFloat(getComputedStyle(el).paddingLeft) + "
        "parseFloat(getComputedStyle(el).borderLeftWidth)"
    )
    assert compact_inset < expected
    assert box(chip)["x"] - tray_box["x"] == pytest.approx(compact_inset, abs=TOLERANCE)


def test_queued_rows_and_nested_workspace_share_the_tray_grid(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    # Queue busy follow-ups instead of steering them (Always steer defaults on).
    page.add_init_script("localStorage.setItem('omnigent:always-steer', 'false')")
    open_live(page, chat, DESKTOP)
    chat.emit_busy("geometry-turn")
    composer = page.get_by_label("Message the agent")
    for message in ("queued one", "queued two"):
        composer.fill(message)
        page.get_by_role("button", name="Send", exact=True).click()
    strip = page.get_by_test_id("composer-queued-strip")
    expect(strip).to_be_visible()
    rows = strip.get_by_role("listitem")
    expect(rows).to_have_count(2)
    row_boxes = [box(rows.nth(0)), box(rows.nth(1))]
    assert row_boxes[0]["x"] == pytest.approx(row_boxes[1]["x"], abs=TOLERANCE)
    assert row_boxes[0]["width"] == pytest.approx(row_boxes[1]["width"], abs=TOLERANCE)
    assert row_boxes[0]["height"] == pytest.approx(row_boxes[1]["height"], abs=TOLERANCE)
    columns = []
    for index in range(2):
        row = rows.nth(index)
        columns.append(
            {
                "status": box(row.locator(":scope > *:first-child")),
                "label": box(row.locator("span.truncate").first),
                "trailing": box(row.locator(":scope > span").last),
            }
        )
    for name in ("status", "label", "trailing"):
        assert columns[0][name]["x"] == pytest.approx(columns[1][name]["x"], abs=TOLERANCE)
    assert_primitive_inset(columns[0]["status"]["x"] - box(strip)["x"])
    tray = page.get_by_test_id("composer-workspace-controls")
    assert tray.evaluate("el => parseFloat(getComputedStyle(el).borderTopWidth)") == pytest.approx(
        0
    )
    assert box(strip)["x"] == pytest.approx(box(tray)["x"], abs=TOLERANCE)
    card = box(page.locator("[data-composer-card]"))
    input_box = box(composer)
    tray_box = box(tray)
    assert tray_box["x"] - card["x"] == pytest.approx(input_box["x"] - card["x"], abs=TOLERANCE)
    assert right_inset(card, tray_box) == pytest.approx(tray_box["x"] - card["x"], abs=TOLERANCE)


@pytest.mark.parametrize(
    ("viewport_width", "expected_frame", "prose_ch"),
    [(1920, 768, 80), (2400, 896, 80), (3200, 1280, 120), (4096, 1600, 120)],
    ids=["desktop", "wide", "ultrawide", "4k"],
)
@pytest.mark.parametrize("font_size", [13, 16])
def test_chat_width_scales_while_prose_remains_readable(
    page: Page,
    chat_session_contract: ChatSessionContract,
    viewport_width: int,
    expected_frame: float,
    prose_ch: int,
    font_size: int,
) -> None:
    chat = chat_session_contract
    page.add_init_script(f"localStorage.setItem('omnigent:ui-font-size', '{font_size}')")
    seed_items(
        chat,
        list(
            reversed(
                [
                    message_item("user-prose", "user", "Show prose", response_id="prose"),
                    message_item(
                        "assistant-prose",
                        "assistant",
                        "Responsive prose width marker. " + "Readable sentence. " * 30,
                        response_id="prose",
                    ),
                    message_item("user-table", "user", "Show table", response_id="table"),
                    message_item(
                        "assistant-table",
                        "assistant",
                        "Responsive table width marker.\n\n"
                        "| View | Behavior |\n| --- | --- |\n| Prose | Readable |",
                        response_id="table",
                    ),
                ]
            )
        ),
    )
    open_live(page, chat, {"width": viewport_width, "height": 1080})
    expect(page.get_by_text("Responsive prose width marker.", exact=False)).to_be_visible()
    expect(page.locator("table")).to_be_visible()
    widths = page.evaluate(
        """() => {
          const frame = document.querySelector('.chat-conversation-content');
          const composer = document.querySelector('[data-composer-card]');
          const workspace = document.querySelector(
            '[data-testid="composer-workspace-controls"]').parentElement;
          const bubbles = [...document.querySelectorAll(
            '[data-testid="message-bubble"][data-role="assistant"]')];
          const prose = bubbles.find(b => b.textContent.includes('Responsive prose'));
          const table = bubbles.find(b => b.textContent.includes('Responsive table'));
          const style = getComputedStyle(frame);
          const paragraph = prose.querySelector('.chat-markdown > p');
          const font = getComputedStyle(paragraph);
          const measure = document.createElement('span');
          measure.style.cssText = 'display: inline-block; width: 1ch';
          paragraph.append(measure);
          const ch = measure.getBoundingClientRect().width;
          measure.remove();
          return {
            frame: frame.getBoundingClientRect().width,
            inner: frame.clientWidth
              - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
            prose: paragraph.getBoundingClientRect().width,
            ch,
            fontSize: parseFloat(font.fontSize),
            table: table.getBoundingClientRect().width,
            tableProse: table.querySelector('.chat-markdown > p').getBoundingClientRect().width,
            composer: composer.getBoundingClientRect().width,
            workspace: workspace.getBoundingClientRect().width,
            composerLeft: composer.getBoundingClientRect().left,
            frameLeft: frame.getBoundingClientRect().left,
          };
        }"""
    )
    assert widths["frame"] == pytest.approx(expected_frame, abs=TOLERANCE)
    expected_prose = min(widths["inner"], prose_ch * widths["ch"])
    assert widths["fontSize"] == font_size
    assert widths["prose"] == pytest.approx(expected_prose, abs=TOLERANCE)
    assert widths["table"] == pytest.approx(widths["inner"], abs=TOLERANCE)
    assert widths["tableProse"] == pytest.approx(expected_prose, abs=TOLERANCE)
    assert widths["composer"] == pytest.approx(expected_frame, abs=TOLERANCE)
    assert widths["workspace"] == pytest.approx(expected_frame, abs=TOLERANCE)
    assert widths["composerLeft"] == pytest.approx(widths["frameLeft"], abs=TOLERANCE)

    if viewport_width == 3200:
        page.get_by_role("button", name="Expand right panel").click()
        workspace = page.get_by_role("complementary", name="Workspace")
        expect(workspace).to_be_visible()
        workspace.evaluate(
            "el => Promise.all(el.getAnimations().map(animation => animation.finished))"
        )
        handle = box(workspace.get_by_label("Resize panel"))
        pane = box(page.locator('[class~="@container/chat"]'))
        x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(pane["x"] + 980, y, steps=10)
        page.mouse.up()
        page.wait_for_function(
            "document.querySelector('.chat-conversation-content').clientWidth < 1024"
        )
        for marker in ("Responsive prose width marker.", "Responsive table width marker."):
            paragraph = page.get_by_text(marker, exact=False)
            assert box(paragraph)["width"] == pytest.approx(80 * widths["ch"], abs=TOLERANCE)

        # Between 64rem and 67.5rem of pane the column's centered padding still
        # starves its content box below 64rem, so prose must stay on 80ch —
        # a pane-width query any narrower would widen prose here.
        pane_box = box(page.locator('[class~="@container/chat"]'))
        target_low, target_high = 1032, 1072
        for _ in range(5):
            pane_width = page.evaluate(
                "document.querySelector('.chat-conversation-content').clientWidth"
            )
            if target_low <= pane_width <= target_high:
                break
            handle = box(workspace.get_by_label("Resize panel"))
            x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(pane_box["x"] + (target_low + target_high) / 2, y, steps=10)
            page.mouse.up()
            page.wait_for_timeout(150)
        assert (
            target_low
            <= page.evaluate("document.querySelector('.chat-conversation-content').clientWidth")
            <= target_high
        )
        for marker in ("Responsive prose width marker.", "Responsive table width marker."):
            paragraph = page.get_by_text(marker, exact=False)
            assert box(paragraph)["width"] == pytest.approx(80 * widths["ch"], abs=TOLERANCE)


def test_composer_fits_available_space_while_resizing(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    chat.seed_transcript(1)
    open_live(page, chat)
    for width in (3200, 1920, 1024, 390, 2400):
        page.set_viewport_size({"width": width, "height": 1080})
        dimensions = page.evaluate(
            """() => {
              const frame = document.querySelector('.chat-conversation-content');
              const card = document.querySelector('[data-composer-card]');
              const form = card.closest('form');
              const style = getComputedStyle(form);
              const rect = card.getBoundingClientRect();
              return {
                frame: frame.getBoundingClientRect().width,
                available: form.clientWidth
                  - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
                width: rect.width, left: rect.left, right: rect.right,
              };
            }"""
        )
        assert dimensions["width"] == pytest.approx(
            min(dimensions["frame"], dimensions["available"]), abs=TOLERANCE
        )
        assert dimensions["left"] >= 0 and dimensions["right"] <= width
        assert document_width(page) <= width


def test_composer_hides_native_scrollbar_without_disabling_scroll(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    seed_long_transcript(chat, 20)
    open_live(page, chat, {"width": 1280, "height": 720})
    composer = page.get_by_label("Message the agent")
    transition = page.evaluate(
        r"""async () => {
          const composer = document.querySelector('textarea[aria-label="Message the agent"]');
          const setter = Object.getOwnPropertyDescriptor(
            HTMLTextAreaElement.prototype, 'value').set;
          const samples = [];
          for (let i = 0; i < 20; i += 1) {
            setter.call(composer, Array.from({length: i + 1}, (_, line) =>
              `Draft line ${line}`).join('\n'));
            composer.dispatchEvent(new InputEvent('input', {bubbles: true}));
            await new Promise(resolve => requestAnimationFrame(resolve));
            samples.push({input: getComputedStyle(composer.parentElement).overflowY,
              root: getComputedStyle(document.documentElement).overflowY,
              body: getComputedStyle(document.body).overflowY,
              rootScrollTop: document.scrollingElement.scrollTop});
          }
          return samples;
        }"""
    )
    assert all(
        sample == {"input": "hidden", "root": "hidden", "body": "hidden", "rootScrollTop": 0}
        for sample in transition
    ), transition
    geometry = page.evaluate(
        """() => {
          const composer = document.querySelector('textarea[aria-label="Message the agent"]');
          const transcript = document.querySelector('[role="log"] > div');
          const probe = el => ({
            clientHeight: el.clientHeight,
            scrollHeight: el.scrollHeight,
            scrollbarWidth: getComputedStyle(el).scrollbarWidth,
            webkitDisplay: getComputedStyle(el, '::-webkit-scrollbar').display,
          });
          return { composer: probe(composer), transcript: probe(transcript),
            input: getComputedStyle(composer.parentElement).overflowY,
            root: getComputedStyle(document.documentElement).overflowY,
            body: getComputedStyle(document.body).overflowY };
        }"""
    )
    for surface in ("composer", "transcript"):
        assert geometry[surface]["scrollHeight"] > geometry[surface]["clientHeight"]
        assert geometry[surface]["scrollbarWidth"] == "none"
        assert geometry[surface]["webkitDisplay"] == "none"
    assert geometry["root"] == "hidden" and geometry["body"] == "hidden"
    assert geometry["input"] == "hidden"
    composer.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    assert composer.evaluate("el => el.scrollTop") > 0


@pytest.mark.parametrize("surface", ["landing", "live"])
def test_list_continuation_keeps_the_new_item_in_view(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
) -> None:
    _surface(page, chat_session_contract, surface, DESKTOP)
    composer = _input(page, surface)
    composer.click()
    composer.press_sequentially("- item 1")
    for index in range(2, 13):
        composer.press("Shift+Enter")
        composer.press_sequentially(f"item {index}")
    assert composer.evaluate("el => el.scrollHeight > el.clientHeight")

    composer.press("Shift+Enter")
    expect(composer).to_have_value(re.compile(r"  - item 12\n  - $"))

    def hidden_below_caret() -> float:
        return composer.evaluate("el => el.scrollHeight - el.scrollTop - el.clientHeight")

    try:
        poll_until(lambda: hidden_below_caret() <= TOLERANCE, timeout_s=2, interval_s=0.05)
    except AssertionError:
        pytest.fail(f"new list item is {hidden_below_caret():.0f}px below the visible box")


_ITEMS = "\n".join(f"  - item {index}" for index in range(1, 13))
_TEXT_BELOW = "\n\nmore\ntext\nbelow"


def _line_box(composer: Locator, line: int) -> dict[str, float]:
    """Visual ``line``'s (0-based) top and bottom in scroll coordinates, and the box's view."""
    return composer.evaluate(
        """(el, line) => {
          const style = getComputedStyle(el);
          const lineHeight = parseFloat(style.lineHeight);
          const top = parseFloat(style.paddingTop) + line * lineHeight;
          return {top, bottom: top + lineHeight, scrollTop: el.scrollTop,
            clientHeight: el.clientHeight};
        }""",
        line,
    )


def _line_in_view(composer: Locator, line: int) -> bool:
    """Whether visual ``line`` (0-based) is fully inside the box's scrolled view."""
    box = _line_box(composer, line)
    return (
        box["scrollTop"] <= box["top"] + TOLERANCE
        and box["bottom"] <= box["scrollTop"] + box["clientHeight"] + TOLERANCE
    )


def _align_line(composer: Locator, line: int, edge: str) -> float:
    """Scroll visual ``line`` flush with the box's ``edge`` and return the new scrollTop."""
    box = _line_box(composer, line)
    top = box["top"] if edge == "top" else box["bottom"] - box["clientHeight"]
    scroll_top = composer.evaluate(
        "(el, top) => { el.scrollTop = top; return el.scrollTop; }", top
    )
    assert scroll_top == pytest.approx(top, abs=TOLERANCE), f"line {line} cannot reach the {edge}"
    return scroll_top


def _assert_scrolls_to_reveal(composer: Locator, line: int, scroll_before: float) -> None:
    """Wait for the nearest scrollTop to ``scroll_before`` that shows visual ``line`` fully."""
    box = _line_box(composer, line)
    expected = min(max(scroll_before, box["bottom"] - box["clientHeight"]), box["top"])

    def scroll_top() -> float:
        return composer.evaluate("el => el.scrollTop")

    try:
        poll_until(lambda: abs(scroll_top() - expected) <= TOLERANCE, timeout_s=2, interval_s=0.05)
    except AssertionError:
        pytest.fail(
            f"scrollTop is {scroll_top():.1f} ({scroll_before:.1f} before); "
            f"{expected:.1f} shows line {line} with the least scrolling"
        )


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        pytest.param("Alt+Enter", _ITEMS + "\n", id="alt-enter"),
        pytest.param("paste", _ITEMS + "\nalpha\nbeta", id="paste"),
        pytest.param(
            "Shift+Enter above more text", _ITEMS + "\n  - " + _TEXT_BELOW, id="list-mid-draft"
        ),
    ],
)
def test_inserted_lines_scroll_in_without_jumping_past_the_caret(
    page: Page,
    chat_session_contract: ChatSessionContract,
    edit: str,
    expected: str,
) -> None:
    chat = chat_session_contract
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=chat.base_url)
    _surface(page, chat, "landing", DESKTOP)
    composer = _input(page, "landing")
    composer.click()
    composer.fill(_ITEMS)
    if edit.endswith("above more text"):
        composer.evaluate(
            """(el, below) => {
              el.setRangeText(below, el.value.length, el.value.length, "preserve");
              el.dispatchEvent(new Event("input", { bubbles: true }));
            }""",
            _TEXT_BELOW,
        )

    def hidden_below() -> float:
        return composer.evaluate("el => el.scrollHeight - el.scrollTop - el.clientHeight")

    hidden_before = hidden_below()
    assert composer.evaluate("el => el.scrollTop") > 0
    assert _line_in_view(composer, _ITEMS.count("\n"))
    if edit == "paste":
        page.evaluate("text => navigator.clipboard.writeText(text)", "\nalpha\nbeta")
        page.keyboard.press("ControlOrMeta+V")
    else:
        composer.press(edit.split()[0])
    expect(composer).to_have_value(expected)

    try:
        poll_until(
            lambda: abs(hidden_below() - hidden_before) <= TOLERANCE,
            timeout_s=2,
            interval_s=0.05,
        )
    except AssertionError:
        pytest.fail(
            f"{hidden_below():.0f}px is below the box after {edit}, {hidden_before:.0f}px before"
        )


@pytest.mark.parametrize(
    ("caret_line", "aligned_line", "padding", "scrolls"),
    [
        pytest.param(0, 15, None, True, id="caret-above-the-box"),
        pytest.param(11, 15, None, False, id="caret-in-view"),
        # Padding like the Inbox reply box's; the new line is flush with or just below the bottom.
        pytest.param(10, 11, "8px 10px", False, id="padded-new-line-at-the-bottom-edge"),
        pytest.param(10, 10, "8px 10px", True, id="padded-new-line-below-the-box"),
    ],
)
def test_alt_enter_scrolls_only_as_far_as_the_caret_line(
    page: Page,
    chat_session_contract: ChatSessionContract,
    caret_line: int,
    aligned_line: int,
    padding: str | None,
    scrolls: bool,
) -> None:
    _surface(page, chat_session_contract, "landing", DESKTOP)
    composer = _input(page, "landing")
    composer.click()
    draft = _ITEMS + _TEXT_BELOW
    composer.fill(draft)
    if padding:
        composer.evaluate("(el, padding) => { el.style.padding = padding; }", padding)
    caret = len("\n".join(draft.split("\n")[: caret_line + 1]))
    composer.evaluate("(el, caret) => el.setSelectionRange(caret, caret)", caret)
    scroll_before = _align_line(composer, aligned_line, "bottom")
    assert _line_in_view(composer, caret_line + 1) is not scrolls

    composer.press("Alt+Enter")
    expect(composer).to_have_value(draft[:caret] + "\n" + draft[caret:])
    _assert_scrolls_to_reveal(composer, caret_line + 1, scroll_before)


@pytest.mark.parametrize(
    ("aligned_line", "edge", "scrolls"),
    [
        pytest.param(12, "bottom", True, id="caret-below-the-box"),
        pytest.param(13, "top", False, id="caret-in-view"),
    ],
)
def test_paste_inside_a_wrapped_word_scrolls_only_as_far_as_its_line(
    page: Page,
    chat_session_contract: ChatSessionContract,
    aligned_line: int,
    edge: str,
    scrolls: bool,
) -> None:
    chat = chat_session_contract
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=chat.base_url)
    _surface(page, chat, "landing", DESKTOP)
    composer = _input(page, "landing")
    composer.click()
    # Too long for one line, the word moves below "wrap" (line 12) before it breaks,
    # though the text up to the caret alone would fit after "wrap".
    draft = _ITEMS + "\nwrap " + "x" * 400 + "\n" + _ITEMS
    caret = len(_ITEMS + "\nwrap x")
    composer.fill(draft)
    composer.evaluate("(el, caret) => el.setSelectionRange(caret, caret)", caret)
    scroll_before = _align_line(composer, aligned_line, edge)
    assert _line_in_view(composer, 13) is not scrolls
    assert _line_in_view(composer, 12) is scrolls

    page.evaluate("text => navigator.clipboard.writeText(text)", "y")
    page.keyboard.press("ControlOrMeta+V")
    expect(composer).to_have_value(draft[:caret] + "y" + draft[caret:])
    _assert_scrolls_to_reveal(composer, 13, scroll_before)


@pytest.mark.browser_context_args(has_touch=True)
def test_composer_growth_reflows_without_covering_output(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    seed_long_transcript(chat, 20)
    open_live(page, chat, {"width": 1280, "height": 720})
    composer = page.get_by_label("Message the agent")
    composer.click()
    baseline = settled_geometry(page)

    def assert_clearance(state: dict, label: str) -> None:
        expected_overlap = state["overlayHeight"] if state["mobileOverlay"] else 0
        assert state["overlap"] == pytest.approx(expected_overlap, abs=TOLERANCE), (label, state)
        assert state["lastMessageBottom"] <= state["composerTop"] + TOLERANCE, (label, state)
        assert state["formMarginTop"] == 0, (label, state)
        assert state["distanceFromBottom"] <= TOLERANCE, (label, state)

    def assert_reader_anchor(before: dict, after: dict, label: str) -> None:
        assert after["viewport"][2] == pytest.approx(before["viewport"][2], abs=TOLERANCE), (
            label,
            before,
            after,
        )
        assert len(after["messageTops"]) == len(before["messageTops"]), (label, before, after)
        assert after["messageTops"] == pytest.approx(before["messageTops"], abs=TOLERANCE), (
            label,
            before,
            after,
        )

    assert baseline["railTicks"], baseline
    assert_clearance(baseline, "baseline")

    page.locator('[role="log"] > div').first.hover()
    page.mouse.wheel(0, -50)
    near_bottom_escaped = settled_geometry(page)
    assert near_bottom_escaped["distanceFromBottom"] == pytest.approx(50, abs=TOLERANCE)
    for _ in range(3):
        composer.press("Shift+Enter")
    near_bottom_grown = settled_geometry(page)
    assert_reader_anchor(near_bottom_escaped, near_bottom_grown, "near-bottom escaped growth")
    assert abs(near_bottom_grown["overlap"]) <= TOLERANCE

    for _ in range(3):
        composer.press("Backspace")
    settled_geometry(page)
    scroll_to_distance_from_bottom(page, 0)
    assert_clearance(settled_geometry(page), "after near-bottom reset")

    for _ in range(3):
        composer.press("Shift+Enter")
    grown = settled_geometry(page)
    growth = grown["composerHeight"] - baseline["composerHeight"]
    assert growth > 0
    assert baseline["viewport"][0] - grown["viewport"][0] == pytest.approx(growth, abs=TOLERANCE)
    assert abs(grown["overlap"]) <= TOLERANCE
    assert grown["lastMessageBottom"] <= grown["composerTop"] + TOLERANCE
    assert grown["distanceFromBottom"] <= TOLERANCE
    composer.type("hello", delay=20)
    typed = settled_geometry(page)
    for key in (
        "messageTops",
        "composerHeight",
        "composerTop",
        "transcriptBottom",
        "viewport",
        "railTicks",
    ):
        assert typed[key] == grown[key], ("after typing", key, grown[key], typed[key])
    assert_clearance(typed, "after typing")

    for _ in range(len("hello") + 3):
        composer.press("Backspace")
    shrunk = settled_geometry(page)
    assert shrunk["composerHeight"] == baseline["composerHeight"]
    for key in ("messageTops", "composerTop", "transcriptBottom", "viewport", "railTicks"):
        assert shrunk[key] == pytest.approx(baseline[key], abs=TOLERANCE), (
            "after deleting",
            key,
            baseline[key],
            shrunk[key],
        )
    assert_clearance(shrunk, "after deleting")

    page.set_viewport_size({"width": 500, "height": 713})
    page.reload()
    expect(page.get_by_text("Turn 20 response", exact=False).first).to_be_visible()
    expect(page.get_by_label("Message the agent")).to_be_visible()
    composer = page.get_by_label("Message the agent")
    composer.click()
    touch_baseline = settled_geometry(page)
    assert_clearance(touch_baseline, "native touch baseline")
    with native_touch_emulation(page) as touch_session:
        touch = scroll_with_native_touch(page, touch_session)
        assert touch["settledDistance"] > 100, touch
        assert touch["settledScrollTop"] < touch["initialScrollTop"], touch
        assert "pointercancel" in touch["events"] and "scroll" in touch["events"], touch
        assert touch["events"].index("pointercancel") < touch["events"].index("scroll"), touch
        assert touch["events"][-1] == "scrollend", touch
        touch_settled = settled_geometry(page)
        assert touch_settled["distanceFromBottom"] == pytest.approx(
            touch["settledDistance"], abs=8
        )
        composer.press("Shift+Enter")
        touch_grown = settled_geometry(page)
        assert_reader_anchor(touch_settled, touch_grown, "native touch composer growth")
        assert touch_grown["overlap"] == pytest.approx(touch_grown["overlayHeight"], abs=TOLERANCE)

    page.set_viewport_size({"width": 1280, "height": 720})
    # Rows measured under touch keep their larger message-font heights after
    # unmounting; reload so the desktop checks start from desktop measurements.
    page.reload()
    expect(page.get_by_text("Turn 20 response", exact=False).first).to_be_visible()
    composer = page.get_by_label("Message the agent")
    composer.click()
    composer.fill("")
    settled_geometry(page)
    scroll_to_distance_from_bottom(page, 180)
    escaped = settled_geometry(page)
    assert escaped["distanceFromBottom"] == pytest.approx(180, abs=TOLERANCE)
    appended = append_streamed_output(page, 240)
    streamed = settled_geometry(page)
    added_height = streamed["viewport"][1] - appended["before"]["scrollHeight"]
    assert added_height > 0
    assert appended["after"]["scrollTop"] == appended["before"]["scrollTop"]
    assert streamed["distanceFromBottom"] == pytest.approx(
        escaped["distanceFromBottom"] + added_height, abs=TOLERANCE
    )
    for _ in range(3):
        composer.press("Shift+Enter")
    streamed_grown = settled_geometry(page)
    assert_reader_anchor(streamed, streamed_grown, "streamed composer growth")
    assert abs(streamed_grown["overlap"]) <= TOLERANCE

    for _ in range(3):
        composer.press("Backspace")
    settled_geometry(page)
    append_streamed_output(page, 120)
    after_more_output = settled_geometry(page)
    user_distance = after_more_output["distanceFromBottom"] + 70
    scroll_to_distance_from_bottom(page, user_distance)
    after_user_scroll = settled_geometry(page)
    assert after_user_scroll["distanceFromBottom"] == pytest.approx(user_distance, abs=TOLERANCE)
    for _ in range(3):
        composer.press("Shift+Enter")
    after_user_scroll_grown = settled_geometry(page)
    assert_reader_anchor(after_user_scroll, after_user_scroll_grown, "reader composer growth")
    assert abs(after_user_scroll_grown["overlap"]) <= TOLERANCE

    for _ in range(3):
        composer.press("Backspace")
    settled_geometry(page)
    scroll_to_distance_from_bottom(page, 180)
    same_frame_escaped = settled_geometry(page)
    combined = append_output_during_composer_reflow(page, 240, 90)
    same_frame_grown = settled_geometry(page)
    assert same_frame_grown["viewport"][1] > combined["before"]["scrollHeight"]
    assert same_frame_grown["viewport"][0] < combined["before"]["clientHeight"]
    assert page.locator('[data-testid="same-frame-output-probe"]').count() == 1
    assert page.locator('[data-testid="during-reflow-output-probe"]').count() == 1
    assert_reader_anchor(same_frame_escaped, same_frame_grown, "same-frame reflow")
    assert abs(same_frame_grown["overlap"]) <= TOLERANCE

    composer.fill("")
    settled_geometry(page)
    scroll_to_distance_from_bottom(page, 400)
    button_escaped = settled_geometry(page)
    assert button_escaped["distanceFromBottom"] == pytest.approx(400, abs=TOLERANCE)
    button = page.locator('[role="log"] button:has(svg.lucide-arrow-down)')
    expect(button).to_be_visible()
    button.click()
    button_relocked = settled_geometry(page)
    assert button_relocked["distanceFromBottom"] <= TOLERANCE
    for _ in range(3):
        composer.press("Shift+Enter")
    button_relocked_grown = settled_geometry(page)
    assert button_relocked_grown["composerHeight"] > button_relocked["composerHeight"]
    assert_clearance(button_relocked_grown, "button relock growth")
    append_streamed_output(page, 80)
    poll_until(
        lambda: page.evaluate(GEOMETRY_PROBE)["distanceFromBottom"] <= TOLERANCE,
        timeout_s=15,
        interval_s=0.05,
    )

    composer.fill("")
    settled_geometry(page)
    scroll_to_distance_from_bottom(page, 320)
    send_escaped = settled_geometry(page)
    assert send_escaped["distanceFromBottom"] == pytest.approx(320, abs=TOLERANCE)
    composer.fill("round-three line one\nline two\nline three")
    assert settled_geometry(page)["distanceFromBottom"] >= 319
    chat.event_ack = {"queued": False, "item_id": "geometry-send-item"}
    page.get_by_role("button", name="Send", exact=True).click()
    assert settled_geometry(page)["distanceFromBottom"] <= TOLERANCE
    composer.fill("next draft\nline two\nline three")
    send_relocked_grown = settled_geometry(page)
    assert_clearance(send_relocked_grown, "growth after send")
    expect(composer).to_be_focused()


def test_composer_growth_stays_bottom_pinned_every_frame(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    seed_long_transcript(chat, 20)
    open_live(page, chat, {"width": 1280, "height": 720})
    composer = page.get_by_label("Message the agent")
    composer.click()
    baseline = settled_geometry(page)
    assert baseline["distanceFromBottom"] <= TOLERANCE
    distances = page.evaluate(
        """async () => {
          const ta = document.querySelector('textarea[aria-label="Message the agent"]');
          const scroller = ta.closest('form').parentElement.querySelector('[role="log"] > div');
          const samples = []; let sampling = true;
          const sample = () => { samples.push(
            scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop);
            if (sampling) requestAnimationFrame(sample); };
          requestAnimationFrame(sample);
          const setter = Object.getOwnPropertyDescriptor(
            HTMLTextAreaElement.prototype, 'value').set;
          for (let i = 0; i < 3; i += 1) {
            setter.call(ta, ta.value + '\\n');
            ta.dispatchEvent(new InputEvent('input', {bubbles: true}));
            await new Promise(resolve => setTimeout(resolve, 60));
          }
          sampling = false;
          await new Promise(resolve => setTimeout(resolve, 100));
          return samples;
        }"""
    )
    assert max(distances, default=0) <= TOLERANCE
    grown = settled_geometry(page)
    assert grown["composerHeight"] > baseline["composerHeight"]
    assert grown["distanceFromBottom"] <= TOLERANCE


def test_phone_composer_growth_keeps_the_bottom_through_a_scroll_before_remeasure(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    seed_long_transcript(chat, 20)
    open_live(page, chat, PHONE)
    # After a reload, rows measuring shorter than their estimates can clamp the
    # scroll position, which releases StickToBottom's lock at the bottom; then
    # only the composer growth pin holds it.
    page.reload()
    expect(page.get_by_text("Turn 20 response", exact=False).first).to_be_visible()
    start = settled_geometry(page)
    assert start["mobileOverlay"], start
    assert start["distanceFromBottom"] <= TOLERANCE, start
    # Until the overlay re-measures, a grown composer shortens the transcript's
    # viewport. A scroll event read in that window (in practice the growth pin's
    # own, a frame late) is not the reader leaving the bottom.
    stale = page.evaluate(
        """() => {
          const ta = document.querySelector('textarea[aria-label="Message the agent"]');
          const form = ta.closest('form');
          const scroller = form.parentElement.querySelector('[role="log"] > div');
          const surface = form.closest('[data-chat-surface]');
          form.style.minHeight = `${form.getBoundingClientRect().height + 40}px`;
          const stale = {
            overlayHeight: Math.round(parseFloat(
              getComputedStyle(surface).getPropertyValue('--session-composer-height')) || 0),
            distanceFromBottom: Math.round(
              scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop),
          };
          scroller.dispatchEvent(new Event('scroll'));
          return stale;
        }"""
    )
    assert stale["overlayHeight"] == pytest.approx(start["overlayHeight"], abs=TOLERANCE), stale
    assert stale["distanceFromBottom"] > TOLERANCE, (start, stale)
    grown = settled_geometry(page)
    assert grown["overlayHeight"] == pytest.approx(start["overlayHeight"] + 40, abs=TOLERANCE)
    assert grown["distanceFromBottom"] <= TOLERANCE, (start, grown)


def _single_reply(chat: ChatSessionContract, words: int) -> None:
    seed_items(
        chat,
        list(
            reversed(
                [
                    message_item("ghost-user", "user", "Summarize layout", response_id="ghost"),
                    message_item(
                        "ghost-assistant",
                        "assistant",
                        " ".join(f"word{index:04d}" for index in range(words)),
                        response_id="ghost",
                    ),
                ]
            )
        ),
    )


def _fully_visible_state(page: Page) -> dict:
    return page.evaluate(
        """() => {
          const el = document.querySelector('.transcript-hide-native-scrollbar');
          const thumb = document.querySelector('[data-testid="transcript-scrollbar-thumb"]');
          const messages = [...el.querySelectorAll('[data-role]')];
          const rect = el.getBoundingClientRect();
          return { max: el.scrollHeight - el.clientHeight, thumb: !!thumb,
            first: Math.round(messages[0].getBoundingClientRect().top),
            last: Math.round(messages.at(-1).getBoundingClientRect().bottom),
            top: Math.round(rect.top), bottom: Math.round(rect.bottom),
            width: Math.round(rect.width) };
        }"""
    )


def test_fully_visible_transcript_paints_no_scrollbar(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    _single_reply(chat, 140)
    open_live(page, chat, {"width": 1400, "height": 900})
    page.get_by_role("button", name="Expand right panel").click()
    expect(page.get_by_role("complementary", name="Workspace")).to_be_visible()
    expect(page.get_by_text("word0000", exact=False)).to_be_visible()
    page.wait_for_timeout(1200)
    state = _fully_visible_state(page)
    assert state["first"] >= state["top"] and state["last"] <= state["bottom"] - 32
    assert state["max"] <= TOLERANCE, state
    assert not state["thumb"], state


def test_panel_resize_does_not_summon_a_ghost_scrollbar(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    _single_reply(chat, 95)
    chat.update_session(workspace="/workspace")
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/environments/default",
        {"metadata": {"root": "/workspace"}},
    )
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/environments/default/changes",
        list_payload([]),
    )
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/environments/default/filesystem",
        list_payload([]),
    )
    open_live(page, chat, {"width": 1600, "height": 1000})
    page.get_by_role("button", name="Expand right panel").click()
    workspace = page.get_by_role("complementary", name="Workspace")
    expect(workspace).to_be_visible()
    workspace.evaluate(
        "el => Promise.all(el.getAnimations().map(animation => animation.finished))"
    )
    before = _fully_visible_state(page)
    handle = box(workspace.get_by_label("Resize panel"))
    x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
    violations = []
    page.mouse.move(x, y)
    page.mouse.down()
    for delta in range(0, -380, -20):
        page.mouse.move(x + delta, y, steps=2)
        page.wait_for_timeout(60)
        state = _fully_visible_state(page)
        if state["thumb"] and state["max"] <= 24 and state["last"] <= state["bottom"] - 32:
            violations.append(state)
    page.mouse.up()
    after = _fully_visible_state(page)
    assert after["width"] < before["width"] - 40
    assert after["last"] > before["last"]
    assert after["last"] <= after["bottom"] - 32
    assert not after["thumb"] and not violations


def test_scrollbar_thumb_drags_by_touch(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    seed_long_transcript(chat, 30, paragraphs=6)
    # Desktop layout: the mobile composer overlays the thumb parked at the bottom.
    open_live(page, chat, {"width": 1200, "height": 1280})
    tag_scroller(page)
    expect(page.get_by_test_id("transcript-scrollbar-thumb")).to_be_visible()
    # The first drag over rows replaces their estimated heights with measured ones, which
    # shrinks the scroll range under it. Warm them up so both drags travel the same range.
    park_at_bottom(page)
    drag_thumb_with_mouse(page, -200)
    bottom = park_at_bottom(page)
    drag_thumb_with_mouse(page, -200)
    mouse_delta = bottom["scrollTop"] - scroll_state(page)["scrollTop"]
    assert mouse_delta > 200
    bottom = park_at_bottom(page)
    page.evaluate(
        """() => {
          const thumb = document.querySelector('[data-testid="transcript-scrollbar-thumb"]');
          window.__thumbEvents = [];
          for (const type of ['pointerdown', 'pointermove', 'pointerup', 'pointercancel'])
            thumb.addEventListener(type, event => window.__thumbEvents.push(
              `${event.type}:${event.pointerType}`));
        }"""
    )
    drag_thumb_with_touch(page, -200)
    touch_delta = bottom["scrollTop"] - scroll_state(page)["scrollTop"]
    assert touch_delta > mouse_delta * 0.5, page.evaluate("() => window.__thumbEvents")
