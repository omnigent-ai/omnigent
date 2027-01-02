import { act } from "@testing-library/react";
import { vi } from "vitest";

/**
 * Fakes the iOS app's keyboard frame on a phone-sized window. Returns a setter for the docked
 * keyboard's height; `vi.unstubAllGlobals()` restores the window. `bridge` adds app methods.
 */
export function stubIOSKeyboard(bridge: object = {}): (keyboardHeight: number) => void {
  let keyboardHeight = 0;
  const listeners = new Set<() => void>();
  vi.stubGlobal("innerWidth", 390);
  vi.stubGlobal("innerHeight", 844);
  vi.stubGlobal("visualViewport", Object.assign(new EventTarget(), { height: 844, offsetTop: 0 }));
  vi.stubGlobal("omnigentNative", {
    kind: "ios",
    getKeyboardViewport: () => ({ width: 390, height: 844 - keyboardHeight }),
    onKeyboardViewportChanged: (callback: () => void) => {
      listeners.add(callback);
      return () => listeners.delete(callback);
    },
    ...bridge,
  });
  return (height) =>
    act(() => {
      keyboardHeight = height;
      for (const listener of listeners) listener();
    });
}
