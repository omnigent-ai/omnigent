import { afterEach, describe, expect, it, vi } from "vitest";

import type { ComposerKeyboardEvent } from "@/components/composer/engine/composerInput";

import { isStopResponseKey } from "./stopResponse";

function composerKey(
  overrides: Partial<Omit<ComposerKeyboardEvent, "nativeEvent">> & {
    selection?: [number, number];
    isComposing?: boolean;
  } = {},
): ComposerKeyboardEvent {
  const { selection = [0, 0], isComposing = false, ...fields } = overrides;
  const textarea = document.createElement("textarea");
  textarea.value = "draft text";
  textarea.setSelectionRange(...selection);
  return {
    key: "c",
    code: "KeyC",
    altKey: false,
    ctrlKey: true,
    metaKey: false,
    shiftKey: false,
    repeat: false,
    defaultPrevented: false,
    nativeEvent: new KeyboardEvent("keydown", { key: "c", ctrlKey: true, isComposing }),
    currentTarget: textarea,
    preventDefault: () => {},
    stopPropagation: () => {},
    ...fields,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("isStopResponseKey", () => {
  it("stops on Escape", () => {
    expect(isStopResponseKey(composerKey({ key: "Escape", code: "Escape", ctrlKey: false }))).toBe(
      true,
    );
  });

  it("stops on Ctrl+C when nothing is selected", () => {
    expect(isStopResponseKey(composerKey())).toBe(true);
  });

  it("leaves Ctrl+C to copy while composer text is selected", () => {
    expect(isStopResponseKey(composerKey({ selection: [0, 5] }))).toBe(false);
  });

  it("leaves Ctrl+C to copy while page text is selected", () => {
    vi.spyOn(document, "getSelection").mockReturnValue({
      toString: () => "transcript text",
    } as Selection);
    expect(isStopResponseKey(composerKey())).toBe(false);
  });

  it.each([
    ["Cmd+C", { ctrlKey: false, metaKey: true }],
    ["Ctrl+Shift+C", { shiftKey: true }],
    ["Ctrl+Alt+C", { altKey: true }],
    ["a plain c", { ctrlKey: false }],
    ["Ctrl+X", { key: "x", code: "KeyX" }],
  ])("ignores %s", (_label, fields) => {
    expect(isStopResponseKey(composerKey(fields))).toBe(false);
  });

  it("ignores Ctrl+C during IME composition", () => {
    expect(isStopResponseKey(composerKey({ isComposing: true }))).toBe(false);
  });
});
