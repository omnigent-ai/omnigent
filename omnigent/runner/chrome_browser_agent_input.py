"""Real mouse and keyboard input for the agent's browser tools in the host-owned Chrome.

A port of the desktop app's ``web/electron/src/browserInput.js`` handlers (click,
hover, type, press_key, scroll, check) and ``select_option``. They find elements
and read state with the desktop's own page scripts (see ``chrome_browser_agent``)
and send the input over the DevTools protocol, so the guards are the desktop's:
pickers and native selects are refused, a moving or covered target is followed
or refused, typing goes only to the field that still has focus, and so on. The
error messages are the desktop's, word for word.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

_BUTTON_BITS: Final[Mapping[str, int]] = {"left": 1, "right": 2, "middle": 4}
_MODIFIER_BITS: Final[Mapping[str, int]] = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
_MODIFIER_KEYS: Final[Mapping[str, tuple[str, int]]] = {
    "Alt": ("AltLeft", 18),
    "Control": ("ControlLeft", 17),
    "Meta": ("MetaLeft", 91),
    "Shift": ("ShiftLeft", 16),
}
_MODIFIER_ALIASES: Final[Mapping[str, str]] = {
    "alt": "Alt",
    "option": "Alt",
    "control": "Control",
    "ctrl": "Control",
    "meta": "Meta",
    "cmd": "Meta",
    "command": "Meta",
    "shift": "Shift",
}
# Named keys: (code, keyCode, text).
_NAMED_KEYS: Final[dict[str, tuple[str, int, str | None]]] = {
    "Enter": ("Enter", 13, "\r"),
    "Tab": ("Tab", 9, None),
    "Escape": ("Escape", 27, None),
    "Backspace": ("Backspace", 8, None),
    "Delete": ("Delete", 46, None),
    "Insert": ("Insert", 45, None),
    "ArrowUp": ("ArrowUp", 38, None),
    "ArrowDown": ("ArrowDown", 40, None),
    "ArrowLeft": ("ArrowLeft", 37, None),
    "ArrowRight": ("ArrowRight", 39, None),
    "Home": ("Home", 36, None),
    "End": ("End", 35, None),
    "PageUp": ("PageUp", 33, None),
    "PageDown": ("PageDown", 34, None),
    " ": ("Space", 32, " "),
    **{f"F{n}": (f"F{n}", 111 + n, None) for n in range(1, 13)},
}
_KEY_ALIASES: Final[Mapping[str, str]] = {
    "esc": "Escape",
    "return": "Enter",
    "space": " ",
    "del": "Delete",
}
_NAMED_KEY_BY_LOWER: Final[Mapping[str, str]] = {name.lower(): name for name in _NAMED_KEYS}
# What Shift types on a US keyboard for digits and punctuation: (key, code, keyCode).
_US_SHIFTED: Final[Mapping[str, tuple[str, str, int]]] = {
    **{
        digit: (shifted, f"Digit{digit}", ord(digit))
        for digit, shifted in zip("1234567890", "!@#$%^&*()", strict=True)
    },
    "`": ("~", "Backquote", 192),
    "-": ("_", "Minus", 189),
    "=": ("+", "Equal", 187),
    "[": ("{", "BracketLeft", 219),
    "]": ("}", "BracketRight", 221),
    "\\": ("|", "Backslash", 220),
    ";": (":", "Semicolon", 186),
    "'": ('"', "Quote", 222),
    ",": ("<", "Comma", 188),
    ".": (">", "Period", 190),
    "/": ("?", "Slash", 191),
}
# Inputs whose click opens a native picker over the user's screen.
_PICKER_INPUT_TYPES: Final[frozenset[str]] = frozenset(
    {"date", "datetime-local", "month", "time", "week", "color"}
)
# Keys that open a focused <select>'s or picker's popup.
_POPUP_KEY_CODES: Final[frozenset[str]] = frozenset(
    {"Space", "Enter", "NumpadEnter", "ArrowUp", "ArrowDown", "F4"}
)
_POINTER_SETTLE_TRIES: Final[int] = 3
_SCROLL_POLL_S: Final[float] = 0.05
_SCROLL_SETTLE_MAX_S: Final[float] = 1.5
_SCROLL_START_WAIT_S: Final[float] = 0.3
_CHECK_POLLS: Final[int] = 10
_CHECK_POLL_S: Final[float] = 0.03
_TARGET_KEYS: Final[tuple[str, ...]] = ("ref", "snapshot_id", "selector")


class BrowserActionError(Exception):
    """An action the page or its arguments refused, with what the agent should do."""


class PageScriptError(BrowserActionError):
    """A page script threw: its text is the page's, so it is checked before it's shown."""


def page_originated(error: BaseException) -> bool:
    """Whether *error*, or one it was raised from, carries text the page wrote."""
    seen: BaseException | None = error
    while seen is not None:
        if isinstance(seen, PageScriptError):
            return True
        seen = seen.__cause__
    return False


@dataclass(frozen=True)
class KeyCombo:
    """A parsed ``browser_press_key`` key, e.g. ``Shift+Tab``."""

    modifiers: tuple[str, ...]
    key: str
    code: str
    key_code: int
    text: str | None = None

    def as_desktop(self) -> dict[str, Any]:
        """The shape ``parseKeyCombo`` returns, for comparing with the desktop app."""
        parsed: dict[str, Any] = {
            "modifiers": list(self.modifiers),
            "key": self.key,
            "code": self.code,
            "keyCode": self.key_code,
        }
        if self.text is not None:
            parsed["text"] = self.text
        return parsed


def _single_character(text: str) -> bool:
    """One code point, as the desktop counts characters (``[...text].length``)."""
    return len(text) == 1


def parse_key_combo(combo: object, platform: str = sys.platform) -> KeyCombo:
    """
    Parse ``"Shift+Tab"`` / ``"Control+a"`` / ``"Enter"`` as the desktop app does.

    :param combo: The ``key`` argument.
    :param platform: ``sys.platform``, for ``ControlOrMeta``.
    :raises BrowserActionError: With the desktop's message, for a key it doesn't know.
    """
    if not isinstance(combo, str) or not combo or len(combo) > 64:
        raise BrowserActionError("key must be a non-empty string of at most 64 characters")
    plus_key = combo == "+" or combo.endswith("++")
    split = len(combo) - 2 if plus_key else combo.rfind("+")
    key_name = "+" if plus_key else combo[split + 1 :]
    modifier_text = "" if split < 0 else combo[:split]
    if not key_name:
        raise BrowserActionError(f'key "{combo}" is missing the key after its modifiers')
    modifiers: list[str] = []
    for part in modifier_text.split("+") if modifier_text else []:
        lower = part.strip().lower()
        if lower == "controlormeta":
            modifier: str | None = "Meta" if platform == "darwin" else "Control"
        else:
            modifier = _MODIFIER_ALIASES.get(lower)
        if modifier is None:
            raise BrowserActionError(f'unknown modifier "{part}" in key "{combo}"')
        if modifier not in modifiers:
            modifiers.append(modifier)
    shift = "Shift" in modifiers
    named = key_name if key_name in _NAMED_KEYS else _NAMED_KEY_BY_LOWER.get(key_name.lower())
    name = named or _KEY_ALIASES.get(key_name.lower())
    if name:
        code, key_code, text = _NAMED_KEYS[name]
        return KeyCombo(tuple(modifiers), name, code, key_code, text)
    if not _single_character(key_name):
        raise BrowserActionError(
            f'unknown key "{key_name}"; use a key name like Enter or a single character'
        )
    if shift and key_name in _US_SHIFTED:
        shifted, code, key_code = _US_SHIFTED[key_name]
        return KeyCombo(tuple(modifiers), shifted, code, key_code, shifted)
    char = key_name.upper() if shift and "a" <= key_name <= "z" else key_name
    upper = char.upper()
    if len(upper) == 1 and "A" <= upper <= "Z":
        return KeyCombo(tuple(modifiers), char, f"Key{upper}", ord(upper), char)
    if "0" <= char <= "9":
        return KeyCombo(tuple(modifiers), char, f"Digit{char}", ord(char), char)
    return KeyCombo(tuple(modifiers), char, "", 0, char)


def _is_paste_shortcut(combo: KeyCombo) -> bool:
    """A paste shortcut would put the user's clipboard into the agent's page."""
    with_command = "Control" in combo.modifiers or "Meta" in combo.modifiers
    return (combo.code == "KeyV" and with_command) or (
        combo.code == "Insert" and "Shift" in combo.modifiers
    )


class AgentPage(Protocol):
    """What the handlers need from the agent's attached tab (``chrome_browser_agent``)."""

    async def pin(self, target: Mapping[str, Any]) -> str:
        """Resolve a ref or selector to its node once; returns its object id."""
        ...

    async def page(self, action: str, args: Mapping[str, Any], *, node: str | None = None) -> Any:
        """Run one of the desktop's agent page scripts, on *node* when given."""
        ...

    async def send_input(
        self, method: str, params: Mapping[str, Any], *, document_verified: bool = False
    ) -> None:
        """Send an ``Input.*`` command, refused once the page has navigated away."""
        ...

    async def verify_document(self) -> None:
        """Check the page is still the one the action started on."""
        ...


def _reject_unknown_args(args: Mapping[str, Any], allowed: tuple[str, ...]) -> None:
    if any(key not in allowed for key in args):
        raise BrowserActionError("Unsupported browser action argument")


def _target_from(args: Mapping[str, Any]) -> dict[str, Any]:
    target: dict[str, Any] = {}
    if args.get("ref") is not None:
        target["ref"] = args["ref"]
    if args.get("selector") is not None:
        target["selector"] = args["selector"]
    if args.get("snapshot_id") is not None and "ref" in target:
        target["snapshot_id"] = args["snapshot_id"]
    return target


async def _pin_target(page: AgentPage, args: Mapping[str, Any]) -> str | None:
    target = _target_from(args)
    if not target:
        return None
    return await page.pin(target)


def _without_target(args: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in args.items() if key not in _TARGET_KEYS}


async def _mouse(page: AgentPage, event_type: str, point: Mapping[str, Any], **extra: Any) -> None:
    params: dict[str, Any] = {
        "type": event_type,
        "x": point["x"],
        "y": point["y"],
        "button": "none",
        "buttons": 0,
        "modifiers": 0,
    }
    params.update(extra)
    await page.send_input("Input.dispatchMouseEvent", params)


async def _locate(
    page: AgentPage, node: str | None, *, scroll: str = "center", require_reachable: bool = True
) -> dict[str, Any]:
    point = await page.page("locate", {"scroll": scroll}, node=node)
    if not point.get("inView"):
        raise BrowserActionError("element is outside the visible area after scrolling")
    if require_reachable and point.get("covered"):
        raise BrowserActionError(f"element is covered by {point['covered']} at its center")
    return point


def _refuse_picker(point: Mapping[str, Any]) -> None:
    for tag, input_type, what in (
        (point.get("tag"), point.get("input_type"), "element is"),
        (point.get("hit_tag"), point.get("hit_input_type"), "the click would land on"),
    ):
        if tag == "select":
            raise BrowserActionError(
                f"{what} a native <select> — set it with browser_type, giving the option's "
                "value or label"
            )
        if input_type in _PICKER_INPUT_TYPES:
            raise BrowserActionError(
                f"{what} an <input type={input_type}> picker — use browser_type to set its value"
            )


async def _point_at_rest(
    page: AgentPage,
    point: dict[str, Any],
    remeasure: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Move onto *point* and measure again, following a target hover effects move."""
    at = point
    for attempt in range(1, _POINTER_SETTLE_TRIES + 1):
        await _mouse(page, "mouseMoved", at)
        now = await remeasure(at)
        if abs(now["x"] - at["x"]) <= 1 and abs(now["y"] - at["y"]) <= 1:
            return now
        if attempt == _POINTER_SETTLE_TRIES:
            break
        at = now
    raise BrowserActionError(
        "the element kept moving when the pointer reached it; take a new snapshot and try again"
    )


async def _second_click_point(
    page: AgentPage, node: str | None, at: Mapping[str, Any], button: str
) -> None:
    try:
        now = await _locate(page, node, scroll="none")
    except BrowserActionError as exc:
        raise BrowserActionError(
            f"the first click changed the page ({exc}), so the second click was not sent; take "
            "a new snapshot to see what it did"
        ) from exc
    if abs(now["x"] - at["x"]) > 1 or abs(now["y"] - at["y"]) > 1:
        raise BrowserActionError(
            "the element moved after the first click, so the second click was not sent; take a "
            "new snapshot to see what it did"
        )
    if button == "left":
        _refuse_picker(now)


async def click(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_click``: real presses at the element's center once it's at rest."""
    _reject_unknown_args(args, (*_TARGET_KEYS, "button", "double_click"))
    button = args.get("button", "left")
    if button not in _BUTTON_BITS:
        raise BrowserActionError("button must be left, right or middle")
    if button == "middle" and sys.platform.startswith("linux"):
        raise BrowserActionError(
            "a middle click would paste the user's selection on Linux; nothing was clicked"
        )
    double_click = args.get("double_click")
    if double_click is not None and not isinstance(double_click, bool):
        raise BrowserActionError("double_click must be a boolean")
    node = await _pin_target(page, args)
    point = await _locate(page, node)
    if button == "left":
        _refuse_picker(point)
    at = await _point_at_rest(page, point, lambda _at: _locate(page, node, scroll="none"))
    if button == "left":
        _refuse_picker(at)
    for click_count in range(1, 3 if double_click else 2):
        if click_count == 2:
            await _second_click_point(page, node, at, button)
        await _mouse(
            page,
            "mousePressed",
            at,
            button=button,
            buttons=_BUTTON_BITS[button],
            clickCount=click_count,
        )
        await _mouse(page, "mouseReleased", at, button=button, clickCount=click_count)
    return {"ok": True}


async def hover(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_hover``: move the pointer onto the element."""
    _reject_unknown_args(args, _TARGET_KEYS)
    point = await _locate(page, await _pin_target(page, args))
    await _mouse(page, "mouseMoved", point)
    return {"ok": True}


async def type_text(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_type``: replace the field's content with real text input."""
    _reject_unknown_args(args, (*_TARGET_KEYS, "text"))
    node = await _pin_target(page, args)
    prepared = await page.page("type_prepare", _without_target(args), node=node)
    if prepared.get("mode") == "set":
        return {"ok": True}
    # Focus handlers run after the prepare script; the text goes wherever focus is.
    await page.verify_document()
    await page.page("type_confirm", {})
    text = args.get("text")
    if text:
        await page.send_input("Input.insertText", {"text": text}, document_verified=True)
    else:
        backspace = {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8}
        await page.send_input(
            "Input.dispatchKeyEvent", {"type": "rawKeyDown", **backspace}, document_verified=True
        )
        await page.send_input("Input.dispatchKeyEvent", {"type": "keyUp", **backspace})
    return {"ok": True}


async def press_key(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_press_key``: a real key press, optionally on a focused element."""
    _reject_unknown_args(args, ("key", *_TARGET_KEYS))
    combo = parse_key_combo(args.get("key"))
    if _is_paste_shortcut(combo):
        raise BrowserActionError(
            f"{args.get('key')} would paste the user's clipboard; type text with browser_type"
        )
    node = await _pin_target(page, args)

    async def check_key_target(*, keep: bool = False) -> None:
        if node is not None:
            await page.page("focus_confirm", {"keep": True} if keep else {})
        if combo.code not in _POPUP_KEY_CODES:
            return
        target = await page.page("key_target", {})
        tag, input_type = target.get("tag"), target.get("input_type")
        if tag == "select" or input_type in _PICKER_INPUT_TYPES:
            what = (
                "a native <select>" if tag == "select" else f"an <input type={input_type}> picker"
            )
            raise BrowserActionError(
                f"{args.get('key')} on {what} would open its popup — set it with browser_type "
                "instead; nothing was pressed"
            )

    if node is not None:
        await page.page("focus", {}, node=node)
    await check_key_target(keep=bool(combo.modifiers))
    modifiers = 0
    held: list[str] = []
    try:
        for name in combo.modifiers:
            modifiers |= _MODIFIER_BITS[name]
            code, key_code = _MODIFIER_KEYS[name]
            await page.send_input(
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": name,
                    "code": code,
                    "windowsVirtualKeyCode": key_code,
                    "modifiers": modifiers,
                },
            )
            held.append(name)
        if held:
            await check_key_target()
        # A held Control/Alt/Meta makes the press a shortcut, not text entry.
        text = None if modifiers & ~_MODIFIER_BITS["Shift"] else combo.text
        key = {
            "key": combo.key,
            "code": combo.code,
            "windowsVirtualKeyCode": combo.key_code,
            "modifiers": modifiers,
        }
        down: dict[str, Any] = {"type": "keyDown" if text else "rawKeyDown", **key}
        if text:
            down.update(text=text, unmodifiedText=text)
        await page.send_input("Input.dispatchKeyEvent", down)
        await page.send_input("Input.dispatchKeyEvent", {"type": "keyUp", **key})
    finally:
        for name in reversed(held):
            modifiers &= ~_MODIFIER_BITS[name]
            code, key_code = _MODIFIER_KEYS[name]
            # Released even when the page is gone or the key was refused.
            with contextlib.suppress(Exception):
                await page.send_input(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": name,
                        "code": code,
                        "windowsVirtualKeyCode": key_code,
                        "modifiers": modifiers,
                    },
                )
    return {"ok": True}


async def check(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_check``: click a checkbox, radio or switch until it has the wanted state."""
    _reject_unknown_args(args, (*_TARGET_KEYS, "checked"))
    want = args.get("checked") is not False
    node = await _pin_target(page, args)
    box_args = _without_target(args)
    target = await page.page("check_target", box_args, node=node)
    if target.get("done"):
        return {"ok": True, "checked": target.get("checked")}

    async def remeasure(last: dict[str, Any]) -> dict[str, Any]:
        now = await page.page("check_target", {**box_args, "again": True}, node=node)
        return {**last, **now} if now.get("done") else now

    at = await _point_at_rest(page, target, remeasure)
    if at.get("done"):
        return {"ok": True, "checked": at.get("checked")}
    await _mouse(page, "mousePressed", at, button="left", buttons=1, clickCount=1)
    await _mouse(page, "mouseReleased", at, button="left", clickCount=1)
    state_args = {key: value for key, value in box_args.items() if key != "checked"}
    state: dict[str, Any] = {}
    for _poll in range(_CHECK_POLLS):
        state = await page.page("check_state", {**state_args, "checked": want}, node=node)
        if state.get("checked") == want:
            return {"ok": True, "checked": want}
        await asyncio.sleep(_CHECK_POLL_S)
    still = "checked" if state.get("checked") else "unchecked"
    raise BrowserActionError(f"clicking did not change its state; it is still {still}")


async def scroll(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_scroll``: a wheel over the container, or a direct scroll when none reaches it."""
    _reject_unknown_args(args, (*_TARGET_KEYS, "direction", "amount"))
    node = await _pin_target(page, args)
    scroll_args = _without_target(args)
    target = await page.page("scroll_target", scroll_args, node=node)
    if not target.get("room"):
        return {
            "ok": True,
            "scroll_x": target.get("scroll_x"),
            "scroll_y": target.get("scroll_y"),
            "at_end": True,
            "container": target.get("container"),
        }
    if target.get("x") is None:
        result = await page.page("scroll", scroll_args, node=node)
        return {"ok": True, **result}
    vertical = bool(target.get("vertical"))
    delta = target["delta"]
    await _mouse(
        page,
        "mouseWheel",
        target,
        deltaX=0 if vertical else delta,
        deltaY=delta if vertical else 0,
    )
    started = time.monotonic()
    state = target
    stable = 0
    while time.monotonic() - started < _SCROLL_SETTLE_MAX_S:
        await asyncio.sleep(_SCROLL_POLL_S)
        latest = await page.page("scroll_state", scroll_args)
        moved = latest.get("pos") != target.get("pos")
        stable = stable + 1 if latest.get("pos") == state.get("pos") else 0
        state = latest
        if stable >= 2 and (moved or time.monotonic() - started >= _SCROLL_START_WAIT_S):
            break
    if state.get("outer_moved"):
        raise BrowserActionError(
            f"the wheel scrolled {state['outer_moved']}, not just {state.get('container')}; "
            "take a snapshot to see where the page is"
        )
    at_end = (
        state["pos"] >= state["max"] - 1
        if delta > 0
        else state["pos"] <= (state.get("min") or 0) + 1
    )
    return {
        "ok": True,
        "scroll_x": state.get("scroll_x"),
        "scroll_y": state.get("scroll_y"),
        "at_end": at_end,
        "container": state.get("container"),
    }


async def select_option(page: AgentPage, args: Mapping[str, Any]) -> dict[str, Any]:
    """``browser_select_option``: a page script, as a native dropdown takes no real input."""
    result = await page.page("select_option", args)
    return {"ok": True, **result} if isinstance(result, dict) else {"ok": True}


INPUT_ACTIONS: Final[
    Mapping[str, Callable[[AgentPage, Mapping[str, Any]], Awaitable[dict[str, Any]]]]
] = {
    "click": click,
    "hover": hover,
    "type": type_text,
    "press_key": press_key,
    "check": check,
    "scroll": scroll,
    "select_option": select_option,
}
