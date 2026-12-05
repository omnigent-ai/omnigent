import { beforeEach, describe, expect, it } from "vitest";

import {
  focusFromPointer,
  movesFocus,
  resetFocusOriginForTests,
  trackFocusOrigin,
} from "./focusOrigin";

beforeEach(() => {
  trackFocusOrigin();
  resetFocusOriginForTests();
});

const press = (key: string, init: KeyboardEventInit = {}) =>
  document.body.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, ...init }));

describe("focus origin", () => {
  it.each([["Escape"], ["Enter"], ["Tab"], ["k"]])(
    "is the pointer's after a press, until a key press such as %s",
    (key) => {
      document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
      expect(focusFromPointer()).toBe(true);
      press(key, key === "k" ? { metaKey: true } : {});
      expect(focusFromPointer()).toBe(false);
    },
  );

  it.each([
    ["Tab", true],
    ["ArrowLeft", true],
    ["ArrowDown", true],
    ["Home", true],
    ["End", true],
    ["Escape", false],
    ["Enter", false],
    [" ", false],
    ["f", false],
  ])("counts %s as moving focus: %s", (key, expected) => {
    expect(movesFocus({ key })).toBe(expected);
  });
});
