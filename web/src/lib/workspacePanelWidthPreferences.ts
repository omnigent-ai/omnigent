// Per-device choice of whether the right Workspace panel keeps one width for
// every session. On (the default), resizing it in one session resizes it in all;
// off, each session remembers its own width.

import { createStoredChoicePreference, createStoredPreference } from "./storedChoicePreference";

export const SHARE_WORKSPACE_PANEL_WIDTH_STORAGE_KEY = "omnigent:share-workspace-panel-width";

export const DEFAULT_SHARE_WORKSPACE_PANEL_WIDTH = true;

// Its own key: older builds rewrite the panel-size object without fields they don't know.
export const SHARED_WORKSPACE_PANEL_WIDTH_STORAGE_KEY = "omnigent:shared-workspace-panel-width";

const preference = createStoredChoicePreference(
  SHARE_WORKSPACE_PANEL_WIDTH_STORAGE_KEY,
  ["false", "true"],
  DEFAULT_SHARE_WORKSPACE_PANEL_WIDTH ? "true" : "false",
);

/** Read the preference; storage errors and unknown values mean the default. */
export function readShareWorkspacePanelWidth(): boolean {
  return preference.read() === "true";
}

/** Persist the preference and notify panels already on screen; false if storage refused it. */
export function writeShareWorkspacePanelWidth(shared: boolean): boolean {
  return preference.write(shared ? "true" : "false");
}

/** Re-read after a same-tab write that bypassed `writeShareWorkspacePanelWidth` (settings import). */
export const notifyShareWorkspacePanelWidthChanged = preference.notifyChanged;

/** Live value of the preference, including changes made in other windows. */
export function useShareWorkspacePanelWidth(): boolean {
  return preference.use() === "true";
}

// 0 stands for no shared width chosen yet.
const sharedWidth = createStoredPreference(
  SHARED_WORKSPACE_PANEL_WIDTH_STORAGE_KEY,
  (stored) => {
    const width = Number(stored);
    return Number.isFinite(width) && width > 0 ? width : undefined;
  },
  0,
);

/** The width every session shares, or null before one is chosen. */
export function readSharedWorkspacePanelWidth(): number | null {
  return sharedWidth.read() || null;
}

/** Save the width every session shares; storage failures leave the saved one as it was. */
export function writeSharedWorkspacePanelWidth(widthPx: number): void {
  sharedWidth.write(widthPx);
}
