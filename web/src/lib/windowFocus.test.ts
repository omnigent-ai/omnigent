import { afterEach, describe, expect, it, vi } from "vitest";

import { isAppWindowFocused, subscribeAppWindowFocus } from "./windowFocus";

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: state });
  document.dispatchEvent(new Event("visibilitychange"));
}

afterEach(() => setVisibility("visible"));

describe("app window focus", () => {
  it("follows focus and blur, and any interaction counts as focus", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeAppWindowFocus(listener);
    window.dispatchEvent(new Event("blur"));
    expect(isAppWindowFocused()).toBe(false);
    window.dispatchEvent(new Event("pointerdown"));
    expect(isAppWindowFocused()).toBe(true);
    window.dispatchEvent(new Event("blur"));
    window.dispatchEvent(new Event("focus"));
    expect(isAppWindowFocused()).toBe(true);
    expect(listener).toHaveBeenCalled();
    unsubscribe();
  });

  it("isn't focused while the window is hidden", () => {
    window.dispatchEvent(new Event("focus"));
    setVisibility("hidden");
    expect(isAppWindowFocused()).toBe(false);
    setVisibility("visible");
    expect(isAppWindowFocused()).toBe(true);
  });
});
