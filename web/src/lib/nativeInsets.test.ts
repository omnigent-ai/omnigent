import { afterEach, describe, expect, it, vi } from "vitest";

import type { NativeInsets, NativeSafeAreaInsets } from "@/lib/nativeBridge";
import { initNativeInsets } from "@/lib/nativeInsets";

const SIDES = ["top", "right", "bottom", "left"] as const;

function safeAreaVars(): string[] {
  const style = document.documentElement.style;
  return SIDES.map((side) => style.getPropertyValue(`--omnigent-ios-safe-area-${side}`));
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.documentElement.removeAttribute("style");
});

describe("initNativeInsets", () => {
  it("mirrors the iOS shell's measured safe area onto every edge", () => {
    let emitSafeArea: (insets: NativeSafeAreaInsets) => void = () => {};
    vi.stubGlobal("omnigentNative", {
      kind: "ios",
      onSafeAreaInsets: (callback: (insets: NativeSafeAreaInsets) => void) => {
        emitSafeArea = callback;
        return () => {};
      },
    });

    initNativeInsets();
    emitSafeArea({ top: 50, right: 0, bottom: 34, left: 0 });
    expect(safeAreaVars()).toEqual(["50px", "0px", "34px", "0px"]);

    emitSafeArea({ top: 0, right: 50, bottom: 21, left: 50 });
    expect(safeAreaVars()).toEqual(["0px", "50px", "21px", "50px"]);
  });

  it("keeps bar footprints on shells that predate safe-area reporting", () => {
    vi.stubGlobal("omnigentNative", {
      kind: "ios",
      onNativeInsets: (callback: (insets: NativeInsets) => void) => {
        callback({ topBar: 44, bottomBar: 60 });
        return () => {};
      },
    });

    initNativeInsets();
    const style = document.documentElement.style;
    expect(style.getPropertyValue("--omnigent-native-top-bar")).toBe("44px");
    expect(style.getPropertyValue("--omnigent-native-bottom-bar")).toBe("60px");
    expect(safeAreaVars()).toEqual(["", "", "", ""]);
  });

  it("stops both subscriptions and clears the variables on cleanup", () => {
    const stopBars = vi.fn();
    const stopSafeArea = vi.fn();
    vi.stubGlobal("omnigentNative", {
      kind: "ios",
      onNativeInsets: (callback: (insets: NativeInsets) => void) => {
        callback({ topBar: 44, bottomBar: 60 });
        return stopBars;
      },
      onSafeAreaInsets: (callback: (insets: NativeSafeAreaInsets) => void) => {
        callback({ top: 50, right: 0, bottom: 34, left: 0 });
        return stopSafeArea;
      },
    });

    initNativeInsets()();
    expect(stopBars).toHaveBeenCalledOnce();
    expect(stopSafeArea).toHaveBeenCalledOnce();
    const style = document.documentElement.style;
    expect(style.getPropertyValue("--omnigent-native-top-bar")).toBe("");
    expect(style.getPropertyValue("--omnigent-native-bottom-bar")).toBe("");
    expect(safeAreaVars()).toEqual(["", "", "", ""]);
  });
});
