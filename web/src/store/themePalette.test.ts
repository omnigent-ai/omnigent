import { afterEach, expect, it } from "vitest";
import { DEFAULT_CUSTOM_THEME, STORAGE_KEY as CUSTOM_THEME_STORAGE_KEY } from "@/lib/customTheme";
import { followThemePaletteChanges, useThemePaletteStore } from "./themePalette";

afterEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  useThemePaletteStore.setState({ selection: "omni" });
  document.documentElement.style.removeProperty("--custom-dark-background");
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

it("applies a custom theme another window stored, when its storage event arrives", () => {
  const stop = followThemePaletteChanges();
  try {
    const theme = { ...DEFAULT_CUSTOM_THEME, darkTint: "#1a2b3c" };
    localStorage.setItem(CUSTOM_THEME_STORAGE_KEY, JSON.stringify(theme));
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: CUSTOM_THEME_STORAGE_KEY,
        newValue: JSON.stringify(theme),
      }),
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-background")).toBe(
      "#1a2b3c",
    );
  } finally {
    stop();
  }
});
