import { useSyncExternalStore } from "react";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  FIXED_TERMINAL_SURFACE_PALETTE,
  readTerminalSurfacePalette,
  subscribeTerminalSurfaceColors,
  type TerminalSurfaceColors,
} from "@/lib/terminalPalette";
import {
  readTerminalThemeMode,
  resolveTerminalIsDark,
  subscribeTerminalTheme,
  TERMINAL_THEME_DEFAULT,
  type TerminalThemeMode,
} from "@/lib/terminalThemePreferences";
import { useResolvedThemeMode } from "./useResolvedThemeMode";

// The last mode written while anything followed it: a write broadcasts the intended mode even
// when storage refused it, and readers follow the broadcast, not a re-read.
let broadcastMode: TerminalThemeMode | null = null;
let followers = 0;

function followTerminalTheme(listener: () => void): () => void {
  followers += 1;
  const unsubscribe = subscribeTerminalTheme((mode) => {
    broadcastMode = mode;
    listener();
  });
  return () => {
    unsubscribe();
    followers -= 1;
    if (followers === 0) broadcastMode = null;
  };
}

/** The terminal theme setting, live as Settings or ⌘K change it. */
export function useTerminalThemeMode(): TerminalThemeMode {
  return useSyncExternalStore(
    followTerminalTheme,
    () => broadcastMode ?? readTerminalThemeMode(),
    () => TERMINAL_THEME_DEFAULT,
  );
}

/**
 * Whether terminal surfaces render dark. The terminal theme setting is
 * independent of the app's: "auto" follows the app's resolved appearance,
 * while "light"/"dark" pin it. A Settings change re-renders live via the
 * preference's pub/sub.
 */
export function useTerminalIsDark(): boolean {
  const appIsDark = useResolvedThemeMode() === "dark";
  return resolveTerminalIsDark(useTerminalThemeMode(), appIsDark);
}

const unsubscribed = () => {};
const subscribeNowhere = () => unsubscribed;
const readFixedPalette = () => FIXED_TERMINAL_SURFACE_PALETTE;

/**
 * The terminal's appearance and colors. With `terminal_theme_colors` on they're the theme on
 * screen's, re-rendering when the terminal theme setting, the app's appearance, the palette or a
 * custom theme's colors change; off, they're the fixed terminal colors and the theme isn't watched.
 */
export function useTerminalSurfaceColors(): { isDark: boolean; colors: TerminalSurfaceColors } {
  const isDark = useTerminalIsDark();
  const followTheme = isFeatureEnabled(useServerInfo(), "terminal_theme_colors");
  const read = followTheme ? readTerminalSurfacePalette : readFixedPalette;
  const palette = useSyncExternalStore(
    followTheme ? subscribeTerminalSurfaceColors : subscribeNowhere,
    read,
    read,
  );
  return { isDark, colors: isDark ? palette.dark : palette.light };
}
