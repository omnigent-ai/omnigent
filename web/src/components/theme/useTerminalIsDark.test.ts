import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { applyCustomTheme, DEFAULT_CUSTOM_THEME, deriveCustomTheme } from "@/lib/customTheme";
import { applyImportedSettings } from "@/lib/settingsPortability";
import { fixedTerminalSurfaceColors } from "@/lib/terminalPalette";
import { writeTerminalThemeMode } from "@/lib/terminalThemePreferences";
import { applyThemePalette, PALETTES } from "@/lib/themePalette";

import { useTerminalSurfaceColors, useTerminalThemeMode } from "./useTerminalIsDark";

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  document.documentElement.removeAttribute("style");
});

describe("useTerminalThemeMode", () => {
  it("follows a write from anywhere, such as ⌘K", () => {
    const { result } = renderHook(() => useTerminalThemeMode());
    expect(result.current).toBe("auto");
    act(() => writeTerminalThemeMode("dark"));
    expect(result.current).toBe("dark");
  });

  it("follows a settings import, which writes storage directly", () => {
    const { result } = renderHook(() => useTerminalThemeMode());
    act(() => writeTerminalThemeMode("dark"));
    act(() => {
      applyImportedSettings({ version: 1, settings: { "omnigent:terminal-theme": "light" } });
    });
    expect(result.current).toBe("light");
    // A reader mounted after the import, such as a reopened Settings page, agrees.
    expect(renderHook(() => useTerminalThemeMode()).result.current).toBe("light");
    // An import without the key clears it back to the default.
    act(() => {
      applyImportedSettings({ version: 1, settings: {} });
    });
    expect(result.current).toBe("auto");
  });

  it("follows the mode written even when storage refused it", () => {
    const { result, unmount } = renderHook(() => useTerminalThemeMode());
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    act(() => writeTerminalThemeMode("light"));
    expect(result.current).toBe("light");
    // Once nothing follows it, a new reader starts from storage again.
    unmount();
    expect(renderHook(() => useTerminalThemeMode()).result.current).toBe("auto");
  });
});

describe("useTerminalSurfaceColors", () => {
  const nord = PALETTES.find((palette) => palette.id === "nord")!;
  const withThemeColors =
    (enabled: boolean) =>
    ({ children }: { children: ReactNode }) =>
      createElement(
        CapabilitiesContext.Provider,
        {
          value: { ...SERVER_INFO_OFFLINE_FALLBACK, features: { terminal_theme_colors: enabled } },
        },
        children,
      );
  const renderColors = (enabled = true) =>
    renderHook(() => useTerminalSurfaceColors(), { wrapper: withThemeColors(enabled) });

  it("keeps the fixed colors and doesn't watch the theme with terminal_theme_colors off", () => {
    const observe = vi.spyOn(MutationObserver.prototype, "observe");
    const { result } = renderColors(false);
    expect(result.current).toEqual({ isDark: false, colors: fixedTerminalSurfaceColors(false) });
    act(() => applyThemePalette("nord"));
    expect(result.current.colors).toBe(fixedTerminalSurfaceColors(false));
    act(() => writeTerminalThemeMode("dark"));
    expect(result.current).toEqual({ isDark: true, colors: fixedTerminalSurfaceColors(true) });
    expect(observe).not.toHaveBeenCalled();
  });

  it("follows a palette change and a custom theme's edits while mounted", async () => {
    const { result } = renderColors();
    expect(result.current.isDark).toBe(false);

    act(() => applyThemePalette("nord"));
    await vi.waitFor(() =>
      expect(result.current.colors.background).toBe(nord.tokens.light.background),
    );

    const warm = { ...DEFAULT_CUSTOM_THEME, tint: "#e9dcc3" };
    act(() => {
      applyCustomTheme(warm);
      applyThemePalette("custom");
    });
    await vi.waitFor(() =>
      expect(result.current.colors.background).toBe(deriveCustomTheme(warm).light.background),
    );
    // An edit in the custom theme's editor re-themes without picking the theme again.
    const cooler = { ...warm, tint: "#cfe3d4" };
    act(() => applyCustomTheme(cooler));
    await vi.waitFor(() =>
      expect(result.current.colors.background).toBe(deriveCustomTheme(cooler).light.background),
    );
  });

  it("takes the theme's dark colors for a terminal pinned dark", () => {
    applyThemePalette("nord");
    const { result } = renderColors();
    act(() => writeTerminalThemeMode("dark"));
    expect(result.current).toEqual({
      isDark: true,
      colors: expect.objectContaining({ background: nord.tokens.dark.background }),
    });
  });
});
