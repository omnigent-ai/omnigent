// In a browser ⌘⌥[ toggles the left sidebar, ⌘⌥] the right (Ctrl+Alt on Win/Linux); matches
// the physical bracket keys (not the glyph ⌥ produces), is platform-aware (only
// ⌘ fires on macOS, only Ctrl on Win/Linux), ignores the bare keys / missing-Alt
// / Shift variants / auto-repeat / AltGraph, fully claims the event, and unbinds
// on unmount.

import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { RUN_IN_BACKGROUND_KEY_OWNER } from "@/components/chat/runInBackground";
import { COMPOSER_INPUT_ATTRIBUTE } from "@/components/composer/engine/composerInput";

import { useSidebarToggleHotkeys } from "./useSidebarToggleHotkeys";

/** Dispatch a keydown that reaches window from body (default: Ctrl+Alt+[). */
function press(
  mods: Partial<Pick<KeyboardEvent, "metaKey" | "ctrlKey" | "altKey" | "shiftKey" | "repeat">> = {
    ctrlKey: true,
    altKey: true,
  },
  code = "BracketLeft",
): void {
  document.body.dispatchEvent(
    new KeyboardEvent("keydown", { code, bubbles: true, cancelable: true, ...mods }),
  );
}

afterEach(() => vi.restoreAllMocks());

/** Render for the Ctrl (Win/Linux) path by default; pass isMac=true for ⌘. */
function setup(isMac = false) {
  const onToggleLeft = vi.fn();
  const onToggleRight = vi.fn();
  const utils = renderHook(() => useSidebarToggleHotkeys({ onToggleLeft, onToggleRight }, isMac));
  return { onToggleLeft, onToggleRight, ...utils };
}

describe("useSidebarToggleHotkeys", () => {
  it("Ctrl+Alt+[ toggles only the left sidebar (Win/Linux)", () => {
    const { onToggleLeft, onToggleRight } = setup(false);
    press({ ctrlKey: true, altKey: true }, "BracketLeft");
    expect(onToggleLeft).toHaveBeenCalledTimes(1);
    expect(onToggleRight).not.toHaveBeenCalled();
  });

  it("Ctrl+Alt+] toggles only the right sidebar (Win/Linux)", () => {
    const { onToggleLeft, onToggleRight } = setup(false);
    press({ ctrlKey: true, altKey: true }, "BracketRight");
    expect(onToggleRight).toHaveBeenCalledTimes(1);
    expect(onToggleLeft).not.toHaveBeenCalled();
  });

  it("Cmd+Alt+[ / ] fire on macOS", () => {
    const { onToggleLeft, onToggleRight } = setup(true);
    press({ metaKey: true, altKey: true }, "BracketLeft");
    press({ metaKey: true, altKey: true }, "BracketRight");
    expect(onToggleLeft).toHaveBeenCalledTimes(1);
    expect(onToggleRight).toHaveBeenCalledTimes(1);
  });

  it("ignores Ctrl+Alt on macOS and Cmd+Alt on Win/Linux (wrong modifier)", () => {
    const mac = setup(true);
    press({ ctrlKey: true, altKey: true }, "BracketLeft");
    expect(mac.onToggleLeft).not.toHaveBeenCalled();

    const other = setup(false);
    press({ metaKey: true, altKey: true }, "BracketLeft");
    expect(other.onToggleLeft).not.toHaveBeenCalled();
  });

  it("ignores the bare keys, missing-Alt, and Shift variants", () => {
    const { onToggleLeft, onToggleRight } = setup(false);
    press({}, "BracketLeft"); // bare [
    press({ ctrlKey: true }, "BracketLeft"); // Ctrl+[ alone = browser Back, not ours
    press({ ctrlKey: true, altKey: true, shiftKey: true }, "BracketRight");
    expect(onToggleLeft).not.toHaveBeenCalled();
    expect(onToggleRight).not.toHaveBeenCalled();
  });

  it("ignores other keys held with the modifiers", () => {
    const { onToggleLeft, onToggleRight } = setup(false);
    press({ ctrlKey: true, altKey: true }, "Backslash");
    press({ ctrlKey: true, altKey: true }, "Period");
    expect(onToggleLeft).not.toHaveBeenCalled();
    expect(onToggleRight).not.toHaveBeenCalled();
  });

  it("claims but ignores auto-repeat (holding the chord doesn't flap the panel)", () => {
    const { onToggleLeft } = setup(false);
    const repeated = new KeyboardEvent("keydown", {
      code: "BracketLeft",
      ctrlKey: true,
      altKey: true,
      repeat: true,
      bubbles: true,
      cancelable: true,
    });
    document.body.dispatchEvent(repeated);
    expect(onToggleLeft).not.toHaveBeenCalled();
    expect(repeated.defaultPrevented).toBe(true);
  });

  it("ignores AltGraph chords (Ctrl+Alt produced by intl layouts)", () => {
    const { onToggleLeft, onToggleRight } = setup(false);
    const altGraph = vi
      .spyOn(KeyboardEvent.prototype, "getModifierState")
      .mockImplementation((keyArg) => keyArg === "AltGraph");
    press({ ctrlKey: true, altKey: true }, "BracketLeft");
    press({ ctrlKey: true, altKey: true }, "BracketRight");
    expect(onToggleLeft).not.toHaveBeenCalled();
    expect(onToggleRight).not.toHaveBeenCalled();
    altGraph.mockRestore();
  });

  it("still fires when getModifierState is unavailable (no throw)", () => {
    const { onToggleLeft } = setup(false);
    const ev = new KeyboardEvent("keydown", {
      code: "BracketLeft",
      ctrlKey: true,
      altKey: true,
      bubbles: true,
      cancelable: true,
    });
    // Some environments / synthetic events lack getModifierState; the handler
    // must guard the call rather than throw on every keydown.
    Object.defineProperty(ev, "getModifierState", { value: undefined, configurable: true });
    expect(() => document.body.dispatchEvent(ev)).not.toThrow();
    expect(onToggleLeft).toHaveBeenCalledTimes(1);
  });

  it("claims the event (preventDefault + stopPropagation)", () => {
    setup(false);
    const ev = new KeyboardEvent("keydown", {
      code: "BracketLeft",
      ctrlKey: true,
      altKey: true,
      bubbles: true,
      cancelable: true,
    });
    const stopSpy = vi.spyOn(ev, "stopPropagation");
    document.body.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(true);
    expect(stopSpy).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["claims the chord before a focused terminal", "xterm", false, 1, 0],
    ["leaves the chord to a focused code editor on macOS", "monaco-editor", true, 0, 1],
    ["toggles from a focused code editor on Win/Linux", "monaco-editor", false, 1, 0],
  ])("%s", (_name, surfaceClass, isMac, toggles, surfaceKeydowns) => {
    const { onToggleRight } = setup(isMac);
    const surface = document.createElement("div");
    surface.className = surfaceClass;
    const input = document.createElement("textarea");
    surface.append(input);
    document.body.append(surface);
    onTestFinished(() => surface.remove());
    input.focus();
    const onSurfaceKeyDown = vi.fn();
    input.addEventListener("keydown", onSurfaceKeyDown);

    input.dispatchEvent(
      new KeyboardEvent("keydown", {
        code: "BracketRight",
        ...(isMac ? { metaKey: true } : { ctrlKey: true }),
        altKey: true,
        bubbles: true,
        cancelable: true,
      }),
    );

    expect(onToggleRight).toHaveBeenCalledTimes(toggles);
    expect(onSurfaceKeyDown).toHaveBeenCalledTimes(surfaceKeydowns);
  });

  it("leaves an unset side unclaimed for another binding", () => {
    const onToggleRight = vi.fn();
    renderHook(() => useSidebarToggleHotkeys({ onToggleRight }, false));
    const ev = new KeyboardEvent("keydown", {
      code: "BracketLeft",
      ctrlKey: true,
      altKey: true,
      bubbles: true,
      cancelable: true,
    });
    document.body.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(false);
    press({ ctrlKey: true, altKey: true }, "BracketRight");
    expect(onToggleRight).toHaveBeenCalledTimes(1);
  });

  it("unbinds on unmount", () => {
    const { onToggleLeft, unmount } = setup(false);
    unmount();
    press({ ctrlKey: true, altKey: true }, "BracketLeft");
    expect(onToggleLeft).not.toHaveBeenCalled();
  });
});

describe("useSidebarToggleHotkeys in the desktop app", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    document.body.replaceChildren();
  });

  function setupNative(isMac = false) {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    return setup(isMac);
  }

  function pressB(init: KeyboardEventInit, target: Element = document.body): void {
    target.dispatchEvent(
      new KeyboardEvent("keydown", { key: "b", code: "KeyB", bubbles: true, ...init }),
    );
  }

  it.each([
    { platform: "macOS", isMac: true, modifier: { metaKey: true } },
    { platform: "Win/Linux", isMac: false, modifier: { ctrlKey: true } },
  ])(
    "toggles the left sidebar with Cmd/Ctrl+B and the right with Shift added on $platform",
    ({ isMac, modifier }) => {
      const { onToggleLeft, onToggleRight } = setupNative(isMac);
      pressB(modifier);
      pressB({ ...modifier, shiftKey: true, key: "B" });
      expect(onToggleLeft).toHaveBeenCalledTimes(1);
      expect(onToggleRight).toHaveBeenCalledTimes(1);
    },
  );

  it("drops the browser's Cmd/Ctrl+Alt chords", () => {
    const { onToggleLeft, onToggleRight } = setupNative(false);
    press({ ctrlKey: true, altKey: true }, "BracketLeft");
    press({ ctrlKey: true, altKey: true }, "BracketRight");
    expect(onToggleLeft).not.toHaveBeenCalled();
    expect(onToggleRight).not.toHaveBeenCalled();
  });

  it("leaves Cmd+B to a rich-text editor, where it means Bold", () => {
    const { onToggleLeft, onToggleRight } = setupNative(true);
    const editor = document.createElement("div");
    editor.setAttribute("contenteditable", "true");
    editor.tabIndex = 0;
    document.body.append(editor);
    editor.focus();
    pressB({ metaKey: true }, editor);
    expect(onToggleLeft).not.toHaveBeenCalled();
    pressB({ metaKey: true, shiftKey: true, key: "B" }, editor);
    expect(onToggleRight).toHaveBeenCalledTimes(1);
  });

  it("toggles the left sidebar from the focused composer input (plain text, no Bold binding)", () => {
    const { onToggleLeft, onToggleRight } = setupNative(true);
    const composer = document.createElement("div");
    composer.setAttribute("contenteditable", "true");
    composer.setAttribute(COMPOSER_INPUT_ATTRIBUTE, "");
    composer.tabIndex = 0;
    document.body.append(composer);
    composer.focus();
    pressB({ metaKey: true }, composer);
    expect(onToggleLeft).toHaveBeenCalledTimes(1);
    pressB({ metaKey: true, shiftKey: true, key: "B" }, composer);
    expect(onToggleRight).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "a terminal off macOS, where tmux uses it",
      (owner: HTMLElement) => (owner.className = "xterm"),
    ],
    [
      "a composer input that runs a task in the background with it",
      (owner: HTMLElement, input: HTMLElement) => {
        owner.setAttribute(RUN_IN_BACKGROUND_KEY_OWNER, "");
        input.setAttribute(COMPOSER_INPUT_ATTRIBUTE, "");
      },
    ],
  ])("leaves Ctrl+B to %s", (_owner, markOwner) => {
    const { onToggleLeft, onToggleRight } = setupNative(false);
    const terminal = document.createElement("div");
    const input = document.createElement("textarea");
    markOwner(terminal, input);
    terminal.append(input);
    document.body.append(terminal);
    input.focus();
    pressB({ ctrlKey: true }, input);
    expect(onToggleLeft).not.toHaveBeenCalled();
    pressB({ ctrlKey: true, shiftKey: true, key: "B" }, input);
    expect(onToggleRight).toHaveBeenCalledTimes(1);
  });

  it("keeps Ctrl+B for the sidebar on a backgrounding composer's buttons", () => {
    const { onToggleLeft } = setupNative(false);
    const composer = document.createElement("form");
    composer.setAttribute(RUN_IN_BACKGROUND_KEY_OWNER, "");
    const input = document.createElement("textarea");
    input.setAttribute(COMPOSER_INPUT_ATTRIBUTE, "");
    const interrupt = document.createElement("button");
    composer.append(input, interrupt);
    document.body.append(composer);
    interrupt.focus();
    pressB({ ctrlKey: true }, interrupt);
    expect(onToggleLeft).toHaveBeenCalledTimes(1);
  });
});
