import { afterEach, describe, expect, it, vi } from "vitest";
import {
  clearWidgetSnapshot,
  publishWidgetSnapshot,
  resetWidgetSnapshotsForTests,
  supportsWidgetSnapshot,
} from "./nativeBridge";

const setWidgetSnapshot = vi.fn();
const clearNative = vi.fn();

function setIOS(withWidgets: boolean): void {
  (window as unknown as Record<string, unknown>).omnigentNative = {
    kind: "ios",
    setBadgeCount: () => {},
    notify: () => Promise.resolve(true),
    ...(withWidgets ? { setWidgetSnapshot, clearWidgetSnapshot: clearNative } : {}),
  };
}

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).omnigentNative;
  resetWidgetSnapshotsForTests();
  vi.clearAllMocks();
});

describe("widget snapshot bridge", () => {
  it("sends summaries only to a shell with widgets", () => {
    expect(supportsWidgetSnapshot()).toBe(false);
    publishWidgetSnapshot("{}");
    setIOS(false);
    expect(supportsWidgetSnapshot()).toBe(false);
    publishWidgetSnapshot("{}");
    setIOS(true);
    expect(supportsWidgetSnapshot()).toBe(true);
    publishWidgetSnapshot('{"version":1}');
    expect(setWidgetSnapshot).toHaveBeenCalledExactlyOnceWith('{"version":1}');
  });

  it("stops sending from this page once it signs out", () => {
    setIOS(true);
    clearWidgetSnapshot();
    expect(clearNative).toHaveBeenCalledOnce();
    // A debounced or visibility-triggered send that lands mid sign-out must not
    // put the account back on the widgets.
    publishWidgetSnapshot('{"version":1}');
    expect(setWidgetSnapshot).not.toHaveBeenCalled();
  });
});
