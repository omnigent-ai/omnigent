import { afterEach, describe, expect, it, vi } from "vitest";

import { applyCustomTheme, DEFAULT_CUSTOM_THEME, deriveCustomTheme } from "./customTheme";
import {
  FIXED_TERMINAL_SURFACE_PALETTE,
  fixedTerminalSurfaceColors,
  readTerminalSurfacePalette,
  subscribeTerminalSurfaceColors,
  terminalSurfaceColors,
  terminalSurfaceProps,
} from "./terminalPalette";
import { setEmbedRoot, setEmbedScopeRoot } from "./host";
import { applyThemePalette, PALETTES } from "./themePalette";

const NORD = PALETTES.find((palette) => palette.id === "nord")!;
const OMNI = PALETTES.find((palette) => palette.id === "omni")!;
const WARM = { ...DEFAULT_CUSTOM_THEME, tint: "#e9dcc3", darkTint: "#1c1914", accent: "#c2410c" };

afterEach(() => {
  document.documentElement.removeAttribute("data-theme");
  document.documentElement.removeAttribute("style");
  localStorage.clear();
});

describe("fixedTerminalSurfaceColors", () => {
  it("keeps the fixed terminal colors whatever theme is on screen", () => {
    applyCustomTheme(WARM);
    applyThemePalette("custom");
    expect(fixedTerminalSurfaceColors(false)).toEqual({
      background: "#ffffff",
      foreground: "#18181b",
      muted: "#f4f4f5",
      mutedForeground: "#71717a",
      border: "#e4e4e7",
      destructive: "#c8324c",
      selection: "#0891b233",
    });
    expect(fixedTerminalSurfaceColors(true)).toEqual({
      background: "#0a0a0a",
      foreground: "#e4e4e7",
      muted: "#27272a",
      mutedForeground: "#a1a1aa",
      border: "#27272a",
      destructive: "#e65b77",
      selection: "#22d3ee33",
    });
    expect(FIXED_TERMINAL_SURFACE_PALETTE).toEqual({
      light: fixedTerminalSurfaceColors(false),
      dark: fixedTerminalSurfaceColors(true),
    });
  });
});

describe("terminalSurfaceColors", () => {
  it("takes the default palette's colors when no palette is on screen", () => {
    expect(terminalSurfaceColors(false)).toMatchObject({
      background: OMNI.tokens.light.background,
      foreground: OMNI.tokens.light.foreground,
      selection: OMNI.tokens.light.selectionBackground,
    });
    expect(terminalSurfaceColors(true).background).toBe(OMNI.tokens.dark.background);
  });

  it("takes the palette on screen, in the appearance asked for", () => {
    applyThemePalette("nord");
    expect(terminalSurfaceColors(false)).toMatchObject({
      background: NORD.tokens.light.background,
      foreground: NORD.tokens.light.foreground,
      border: NORD.tokens.light.border,
    });
    // A terminal pinned to the other appearance takes the same palette's other side.
    expect(terminalSurfaceColors(true)).toMatchObject({
      background: NORD.tokens.dark.background,
      mutedForeground: NORD.tokens.dark.mutedForeground,
    });
  });

  it("takes a custom theme's colors as its editor painted them", () => {
    applyCustomTheme(WARM);
    applyThemePalette("custom");
    const painted = deriveCustomTheme(WARM);
    expect(terminalSurfaceColors(false).background).toBe(painted.light.background);
    expect(terminalSurfaceColors(true).background).toBe(painted.dark.background);
    expect(terminalSurfaceColors(true).foreground).toBe(painted.dark.foreground);
  });

  it("derives a custom theme from its saved settings before its colors are painted", () => {
    localStorage.setItem("omnigent:custom-theme", JSON.stringify(WARM));
    applyThemePalette("custom");
    expect(terminalSurfaceColors(false).background).toBe(deriveCustomTheme(WARM).light.background);
  });
});

describe("readTerminalSurfacePalette", () => {
  it("keeps one object until the palette or a custom theme's colors change", () => {
    const first = readTerminalSurfacePalette();
    expect(readTerminalSurfacePalette()).toBe(first);

    applyThemePalette("nord");
    const nord = readTerminalSurfacePalette();
    expect(nord).not.toBe(first);
    expect(nord.dark.background).toBe(NORD.tokens.dark.background);

    applyCustomTheme(WARM);
    applyThemePalette("custom");
    const custom = readTerminalSurfacePalette();
    expect(readTerminalSurfacePalette()).toBe(custom);
    applyCustomTheme({ ...WARM, tint: "#cfe3d4" });
    expect(readTerminalSurfacePalette()).not.toBe(custom);
  });
});

describe("subscribeTerminalSurfaceColors", () => {
  it("hears a palette change and a custom theme's colors changing, until unsubscribed", async () => {
    const listener = vi.fn();
    const unsubscribe = subscribeTerminalSurfaceColors(listener);
    applyThemePalette("nord");
    await vi.waitFor(() => expect(listener).toHaveBeenCalledTimes(1));
    applyCustomTheme(WARM);
    await vi.waitFor(() => expect(listener).toHaveBeenCalledTimes(2));

    unsubscribe();
    applyThemePalette("dracula");
    await Promise.resolve();
    expect(listener).toHaveBeenCalledTimes(2);
  });
});

describe("an observed palette", () => {
  it("is read once between the theme's changes, and again after one", async () => {
    const unsubscribe = subscribeTerminalSurfaceColors(() => {});
    const reads = vi.spyOn(CSSStyleDeclaration.prototype, "getPropertyValue");
    try {
      applyCustomTheme(WARM);
      applyThemePalette("custom");
      await Promise.resolve();
      const first = readTerminalSurfacePalette();
      reads.mockClear();
      expect(readTerminalSurfacePalette()).toBe(first);
      expect(reads).not.toHaveBeenCalled();

      applyCustomTheme({ ...WARM, tint: "#cfe3d4" });
      await vi.waitFor(() => expect(readTerminalSurfacePalette()).not.toBe(first));
    } finally {
      reads.mockRestore();
      unsubscribe();
    }
  });
});

describe("an embedded app's theme roots", () => {
  afterEach(() => {
    setEmbedRoot(null);
    setEmbedScopeRoot(null);
    document.body.replaceChildren();
  });

  it("follows the palette and custom colors on the scope root, until unsubscribed", async () => {
    const scope = document.createElement("div");
    const inner = document.createElement("div");
    scope.append(inner);
    document.body.append(scope);
    setEmbedScopeRoot(scope);
    setEmbedRoot(inner);
    const listener = vi.fn();
    const unsubscribe = subscribeTerminalSurfaceColors(listener);

    applyThemePalette("nord");
    await vi.waitFor(() => expect(listener).toHaveBeenCalled());
    expect(scope).toHaveAttribute("data-theme", "nord");
    expect(document.documentElement).not.toHaveAttribute("data-theme");
    expect(readTerminalSurfacePalette().dark.background).toBe(NORD.tokens.dark.background);

    const calls = listener.mock.calls.length;
    applyCustomTheme(WARM);
    applyThemePalette("custom");
    await vi.waitFor(() => expect(listener.mock.calls.length).toBeGreaterThan(calls));
    expect(scope.style.getPropertyValue("--custom-light-background")).not.toBe("");
    expect(readTerminalSurfacePalette().light.background).toBe(
      deriveCustomTheme(WARM).light.background,
    );

    unsubscribe();
    const settled = listener.mock.calls.length;
    applyThemePalette("dracula");
    await Promise.resolve();
    expect(listener).toHaveBeenCalledTimes(settled);
    // Unobserved again, a read still sees the change.
    expect(readTerminalSurfacePalette().dark.background).toBe(
      PALETTES.find((palette) => palette.id === "dracula")!.tokens.dark.background,
    );
  });
});

describe("terminalSurfaceProps", () => {
  it("repaints a block in the fixed colors, with selected text in the terminal's text color", () => {
    const style = terminalSurfaceProps(fixedTerminalSurfaceColors(true), true).style as Record<
      string,
      string
    >;
    expect(style).toEqual({
      colorScheme: "dark",
      "--background": "#0a0a0a",
      "--foreground": "#e4e4e7",
      "--muted": "#27272a",
      "--muted-foreground": "#a1a1aa",
      "--border": "#27272a",
      "--destructive": "#e65b77",
      "--selection-background": "#22d3ee33",
      "--selection-foreground": "#e4e4e7",
    });
  });

  it("repaints a block in the terminal's colors and appearance", () => {
    applyThemePalette("nord");
    const style = terminalSurfaceProps(terminalSurfaceColors(true), true).style as Record<
      string,
      string
    >;
    expect(style.colorScheme).toBe("dark");
    expect(style["--background"]).toBe(NORD.tokens.dark.background);
    expect(style["--selection-background"]).toBe(NORD.tokens.dark.selectionBackground);
  });
});
