import type { CSSProperties } from "react";

import { deriveCustomTheme, readCustomTheme } from "./customTheme";
import { getStyleRoot, getThemeRoots } from "./host";
import {
  DEFAULT_PALETTE,
  isThemeSelection,
  PALETTE_TOKEN_CSS_NAMES,
  PALETTES,
  type PaletteTokens,
  type ThemeSelection,
} from "./themePalette";

// With `terminal_theme_colors` on, terminal colors come from the active theme, so the xterm
// pane and the chat's terminal-styled shell blocks read as the app's own surface; off, they keep
// the fixed palette below. The terminal theme setting only picks the appearance.

/** The theme colors a terminal surface takes. */
const SURFACE_TOKENS = [
  "background",
  "foreground",
  "muted",
  "mutedForeground",
  "border",
  "selectionBackground",
  "selectionForeground",
] as const satisfies readonly (keyof PaletteTokens)[];

type SurfaceTokens = Pick<PaletteTokens, (typeof SURFACE_TOKENS)[number]>;

/** Errors keep a fixed red in each appearance, as no palette names one. */
const DESTRUCTIVE = { light: "#c8324c", dark: "#e65b77" } as const;

export interface TerminalSurfaceColors {
  background: string;
  foreground: string;
  muted: string;
  mutedForeground: string;
  border: string;
  destructive: string;
  selection: string;
  /**
   * Selected text, as the app's own selection draws it over `selection`. The fixed palette
   * leaves it unset: xterm keeps each cell's own color, and DOM blocks use `foreground`.
   */
  selectionForeground?: string;
}

/** The fixed terminal colors in each appearance; the backgrounds match the default `--card`. */
const FIXED_TERMINAL_COLORS = {
  light: {
    background: "#ffffff",
    foreground: "#18181b",
    muted: "#f4f4f5",
    mutedForeground: "#71717a",
    border: "#e4e4e7",
    destructive: "#c8324c",
    selection: "#0891b233",
  },
  dark: {
    background: "#0a0a0a",
    foreground: "#e4e4e7",
    muted: "#27272a",
    mutedForeground: "#a1a1aa",
    border: "#27272a",
    destructive: "#e65b77",
    selection: "#22d3ee33",
  },
} as const satisfies Record<"light" | "dark", TerminalSurfaceColors>;

/** The fixed terminal colors, whatever theme is on screen, as with `terminal_theme_colors` off. */
export function fixedTerminalSurfaceColors(isDark: boolean): TerminalSurfaceColors {
  return isDark ? FIXED_TERMINAL_COLORS.dark : FIXED_TERMINAL_COLORS.light;
}

/** The palette on screen: the theme root's `data-theme`, which previews set too. */
function activeThemeSelection(): ThemeSelection {
  const selection = getThemeRoots()[0]?.getAttribute("data-theme");
  return isThemeSelection(selection) ? selection : DEFAULT_PALETTE;
}

/** A custom theme's colors as painted, from the `--custom-*` variables its editor sets. */
function customSurfaceTokens(scheme: "light" | "dark"): SurfaceTokens {
  const style = getStyleRoot()?.style;
  let derived: SurfaceTokens | null = null;
  const painted = (token: keyof SurfaceTokens) =>
    style?.getPropertyValue(`--custom-${scheme}-${PALETTE_TOKEN_CSS_NAMES[token]}`).trim() ||
    (derived ??= deriveCustomTheme(readCustomTheme())[scheme])[token];
  return Object.fromEntries(
    SURFACE_TOKENS.map((token) => [token, painted(token)]),
  ) as SurfaceTokens;
}

function surfaceTokens(scheme: "light" | "dark"): SurfaceTokens {
  const selection = activeThemeSelection();
  if (selection === "custom") return customSurfaceTokens(scheme);
  const palette = PALETTES.find((candidate) => candidate.id === selection) ?? PALETTES[0];
  return palette.tokens[scheme];
}

/** The terminal's colors in the given appearance of the theme on screen. */
export function terminalSurfaceColors(isDark: boolean): TerminalSurfaceColors {
  const scheme = isDark ? "dark" : "light";
  const tokens = surfaceTokens(scheme);
  return {
    background: tokens.background,
    foreground: tokens.foreground,
    muted: tokens.muted,
    mutedForeground: tokens.mutedForeground,
    border: tokens.border,
    destructive: DESTRUCTIVE[scheme],
    selection: tokens.selectionBackground,
    selectionForeground: tokens.selectionForeground,
  };
}

/** The terminal's colors in both appearances of one theme. */
export interface TerminalSurfacePalette {
  light: TerminalSurfaceColors;
  dark: TerminalSurfaceColors;
}

/** The fixed colors in both appearances, as one object that never changes. */
export const FIXED_TERMINAL_SURFACE_PALETTE: TerminalSurfacePalette = FIXED_TERMINAL_COLORS;

let cachedPalette: { key: string; palette: TerminalSurfacePalette } | null = null;
/** Every subscriber, notified by one shared observer of the theme roots. */
const listeners = new Set<() => void>();
let observer: MutationObserver | null = null;
/** Whether the cache may be out of date: after a root changed, and always while unobserved. */
let stale = true;

/**
 * The terminal's colors in both appearances of the theme on screen, as one object that stays
 * the same until the theme changes, so React can read it as an external store. While the roots
 * are observed, a read between their changes reuses it without reading the theme again.
 */
export function readTerminalSurfacePalette(): TerminalSurfacePalette {
  if (cachedPalette && !stale) return cachedPalette.palette;
  const selection = activeThemeSelection();
  const key =
    selection === "custom"
      ? JSON.stringify([customSurfaceTokens("light"), customSurfaceTokens("dark")])
      : selection;
  if (cachedPalette?.key !== key) {
    cachedPalette = {
      key,
      palette: { light: terminalSurfaceColors(false), dark: terminalSurfaceColors(true) },
    };
  }
  // Only a live observer can say nothing changed since.
  stale = observer === null;
  return cachedPalette.palette;
}

function observeThemeRoots(): MutationObserver {
  const rootObserver = new MutationObserver(() => {
    stale = true;
    for (const listener of [...listeners]) listener();
  });
  // Standalone, one element is both the theme root and the style root; observing it twice
  // would replace its first filter, so each element is observed once for all it carries.
  const watched = new Map<HTMLElement, string[]>();
  for (const root of getThemeRoots()) watched.set(root, ["data-theme"]);
  const styleRoot = getStyleRoot();
  if (styleRoot) watched.set(styleRoot, [...(watched.get(styleRoot) ?? []), "style"]);
  for (const [element, attributeFilter] of watched) {
    rootObserver.observe(element, { attributes: true, attributeFilter });
  }
  return rootObserver;
}

/** Calls `listener` when the palette on screen, or a custom theme's colors, may have changed. */
export function subscribeTerminalSurfaceColors(listener: () => void): () => void {
  if (typeof MutationObserver === "undefined") return () => {};
  listeners.add(listener);
  if (!observer) {
    observer = observeThemeRoots();
    stale = true;
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size > 0 || !observer) return;
    observer.disconnect();
    observer = null;
    stale = true;
  };
}

/**
 * Props that repaint a DOM block in the terminal's colors by overriding the theme variables its
 * utilities read, for when the terminal theme setting differs from the app's. The block is also a
 * highlight root (index.css), so selections inside it use the terminal's selection colors.
 */
export function terminalSurfaceProps(
  colors: TerminalSurfaceColors,
  isDark: boolean,
): { style: CSSProperties; "data-highlight-root": "" } {
  const style = {
    colorScheme: isDark ? "dark" : "light",
    "--background": colors.background,
    "--foreground": colors.foreground,
    "--muted": colors.muted,
    "--muted-foreground": colors.mutedForeground,
    "--border": colors.border,
    "--destructive": colors.destructive,
    // The selection follows the terminal's appearance, which may not be the app's.
    "--selection-background": colors.selection,
    "--selection-foreground": colors.selectionForeground ?? colors.foreground,
  } as CSSProperties;
  return { style, "data-highlight-root": "" };
}
