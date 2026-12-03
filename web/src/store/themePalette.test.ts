import { afterEach, expect, it } from "vitest";
import { followThemePaletteChanges, useThemePaletteStore } from "./themePalette";

afterEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  useThemePaletteStore.setState({ selection: "omni" });
});

it("applies a palette another window stored, when its storage event arrives", () => {
  const stop = followThemePaletteChanges();
  try {
    localStorage.setItem("omnigent:ui-theme-palette", JSON.stringify("github"));
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: "omnigent:ui-theme-palette",
        newValue: JSON.stringify("github"),
      }),
    );
    expect(document.documentElement.getAttribute("data-theme")).toBe("github");
    expect(useThemePaletteStore.getState().selection).toBe("github");
  } finally {
    stop();
  }
});
