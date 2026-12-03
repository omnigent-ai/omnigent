import { create } from "zustand";

import { type BrandTheme, syncBrandTheme } from "@/lib/brandTheme";
import {
  applyThemePalette,
  readThemePalette,
  type ThemeSelection,
  writeThemePalette,
} from "@/lib/themePalette";

// The committed color palette, shared by Settings and the theme picker so a
// choice made in one shows in the other. Previews never change it.

interface ThemePaletteState {
  selection: ThemeSelection;
  /** Bumps when the registered palette list changes, so palette lists re-render. */
  paletteRevision: number;
}

export const useThemePaletteStore = create<ThemePaletteState>(() => ({
  selection: readThemePalette(),
  paletteRevision: 0,
}));

export function useThemePaletteSelection(): ThemeSelection {
  // Also subscribes to the palette list, which this selection indexes into.
  useThemePaletteStore((state) => state.paletteRevision);
  return useThemePaletteStore((state) => state.selection);
}

/** Persists and applies a palette choice. */
export function commitThemePalette(selection: ThemeSelection): void {
  writeThemePalette(selection);
  applyThemePalette(selection);
  useThemePaletteStore.setState({ selection });
}

/** Registers the server's `branding.theme` palette and re-resolves the selection against it. */
export function syncServerBrandTheme(theme: BrandTheme | null): void {
  syncBrandTheme(theme);
  const selection = readThemePalette();
  applyThemePalette(selection);
  useThemePaletteStore.setState((state) => ({
    selection,
    paletteRevision: state.paletteRevision + 1,
  }));
}

/** Re-reads the stored palette after something else wrote it, such as a settings import. */
export function reloadThemePalette(): void {
  const selection = readThemePalette();
  applyThemePalette(selection);
  useThemePaletteStore.setState({ selection });
}
