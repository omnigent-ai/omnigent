import { afterEach, expect, it } from "vitest";
import {
  readShareWorkspacePanelWidth,
  SHARE_WORKSPACE_PANEL_WIDTH_STORAGE_KEY,
  writeShareWorkspacePanelWidth,
} from "./workspacePanelWidthPreferences";

// Covers the key and boolean mapping; storedChoicePreference.test.ts covers shared storage.
afterEach(() => {
  localStorage.clear();
});

it("shares the width by default and keeps per-session widths only for the exact persisted value", () => {
  expect(readShareWorkspacePanelWidth()).toBe(true);
  localStorage.setItem(SHARE_WORKSPACE_PANEL_WIDTH_STORAGE_KEY, "no");
  expect(readShareWorkspacePanelWidth()).toBe(true);

  expect(writeShareWorkspacePanelWidth(false)).toBe(true);
  expect(localStorage.getItem(SHARE_WORKSPACE_PANEL_WIDTH_STORAGE_KEY)).toBe("false");
  expect(readShareWorkspacePanelWidth()).toBe(false);

  writeShareWorkspacePanelWidth(true);
  expect(localStorage.getItem(SHARE_WORKSPACE_PANEL_WIDTH_STORAGE_KEY)).toBeNull();
});
