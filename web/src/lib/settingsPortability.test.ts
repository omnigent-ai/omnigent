import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CODE_BLOCK_WORD_WRAP_STORAGE_KEY, useCodeBlockWordWrap } from "./codeWrapPreferences";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "./composerSendShortcutPreferences";
import {
  FOLD_ASSISTANT_NARRATION_STORAGE_KEY,
  useFoldAssistantNarration,
} from "./foldNarrationPreferences";
import {
  HIDDEN_PICKER_AGENTS_STORAGE_KEY,
  readHiddenPickerAgents,
  subscribeHiddenPickerAgents,
  writeHiddenPickerAgents,
} from "./pickerEntryVisibility";
import {
  PROJECT_FOLDER_COLLAPSE_STORAGE_KEY,
  PROJECT_FOLDER_PAGE_SIZE,
  PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY,
  useProjectFolderCollapse,
  useProjectFolderPageSize,
} from "./projectFolderPaginationPreferences";
import {
  SESSION_ROW_QUICK_ACTIONS_STORAGE_KEY,
  useSessionRowQuickActions,
} from "./sessionRowQuickActionsPreferences";
import { applyImportedSettings, collectSettings } from "./settingsPortability";
import { SOURCEGRAPH_URL_STORAGE_KEY, useSourcegraphUrl } from "./sourcegraphPreferences";
import {
  NESTED_AGENTS_PLACEMENT_STORAGE_KEY,
  useNestedAgentsPlacement,
} from "./nestedAgentsPlacementPreferences";
import {
  type SessionWorkspaceState,
  readSessionWorkspaceState,
  writeSessionWorkspaceState,
} from "./sessionWorkspaceState";
import {
  PINNED_WORKSPACE_TABS_STORAGE_KEY,
  readInitialWorkspaceTab,
  readPinnedWorkspaceTabs,
  writeDefaultWorkspaceTab,
  writePinnedWorkspaceTabs,
} from "./workspaceTabPreferences";

beforeEach(() => localStorage.clear());

it("keeps pages a session opened when an import pins its first page in the tabs sidebar", () => {
  const state: SessionWorkspaceState = { rightRailTab: "changes", openPanels: ["changes"] };
  writeSessionWorkspaceState("conv", state);
  applyImportedSettings(
    { version: 1, settings: { [PINNED_WORKSPACE_TABS_STORAGE_KEY]: '["files"]' } },
    "tabs",
  );
  expect(readPinnedWorkspaceTabs("tabs")).toEqual(["files"]);
  expect(readSessionWorkspaceState("conv")).toEqual(state);
});

it("round-trips workspace pins and default without restoring stale selections", () => {
  writePinnedWorkspaceTabs(["changes", "subagents"]);
  writeDefaultWorkspaceTab("changes");
  const exported = collectSettings()!;
  applyImportedSettings({ version: 1, settings: {} });
  expect(readPinnedWorkspaceTabs()).toHaveLength(5);
  expect(readInitialWorkspaceTab()).toBe("files");

  writeSessionWorkspaceState("conv", { open: true, rightRailTab: "files" });
  applyImportedSettings(exported);
  expect(readPinnedWorkspaceTabs()).toEqual(["changes", "subagents"]);
  expect(readInitialWorkspaceTab()).toBe("changes");
  expect(readSessionWorkspaceState("conv")).toEqual({ open: true });
});

it("preserves unrelated session selections when importing changed pins without a new default", () => {
  writePinnedWorkspaceTabs(["files", "changes", "subagents"]);
  writeSessionWorkspaceState("files", {
    rightRailTab: "files",
    openFiles: ["README.md"],
    selectedFilePath: "README.md",
  });
  const openedPage: SessionWorkspaceState = { rightRailTab: "github", openPanels: ["github"] };
  writeSessionWorkspaceState("opened", openedPage);
  const browser: SessionWorkspaceState = {
    rightRailTab: "browser",
    selectedBrowserId: "one",
    openBrowsers: ["one"],
  };
  writeSessionWorkspaceState("browser", browser);

  applyImportedSettings({
    version: 1,
    settings: {
      [PINNED_WORKSPACE_TABS_STORAGE_KEY]: '["changes","subagents"]',
      "omnigent:default-workspace-tab": "files",
    },
  });
  expect(readSessionWorkspaceState("files")).toEqual({
    openFiles: ["README.md"],
    selectedFilePath: "README.md",
  });
  expect(readSessionWorkspaceState("opened")).toEqual(openedPage);
  expect(readSessionWorkspaceState("browser")).toEqual(browser);

  applyImportedSettings({
    version: 1,
    settings: {
      [PINNED_WORKSPACE_TABS_STORAGE_KEY]: '["changes","github","subagents"]',
      "omnigent:default-workspace-tab": "files",
    },
  });
  expect(readSessionWorkspaceState("opened")).toEqual(openedPage);
  expect(readSessionWorkspaceState("browser")).toEqual(browser);

  applyImportedSettings({
    version: 1,
    settings: {
      [PINNED_WORKSPACE_TABS_STORAGE_KEY]: '["changes","github","subagents"]',
      "omnigent:default-workspace-tab": "subagents",
    },
  });
  expect(readSessionWorkspaceState("opened")).toEqual({ openPanels: ["github"] });
  expect(readSessionWorkspaceState("browser")).toEqual({ openBrowsers: ["one"] });
});

it.each([
  ['["files","changes","subagents"]', "changes"],
  ['["changes","subagents"]', "subagents"],
] as const)("applies an explicit imported default with pins %s", (pins, defaultTab) => {
  writePinnedWorkspaceTabs(["files", "changes"]);
  writeSessionWorkspaceState("browser", {
    rightRailTab: "browser",
    openBrowsers: ["one"],
    selectedBrowserId: "one",
  });

  applyImportedSettings({
    version: 1,
    settings: {
      [PINNED_WORKSPACE_TABS_STORAGE_KEY]: pins,
      "omnigent:default-workspace-tab": defaultTab,
    },
  });

  expect(readInitialWorkspaceTab()).toBe(defaultTab);
  expect(readSessionWorkspaceState("browser")).toEqual({ openBrowsers: ["one"] });
});

describe.each([
  ["composer shortcut", COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true"],
  ["final-answer fold", FOLD_ASSISTANT_NARRATION_STORAGE_KEY, "true"],
  ["code block word wrap", CODE_BLOCK_WORD_WRAP_STORAGE_KEY, "false"],
])("%s portability", (_label, storageKey, storedValue) => {
  it("exports, imports, and clears the device-local preference", () => {
    localStorage.setItem(storageKey, storedValue);
    expect(collectSettings()?.settings[storageKey]).toBe(storedValue);

    applyImportedSettings({ version: 1, settings: {} });
    expect(localStorage.getItem(storageKey)).toBeNull();

    applyImportedSettings({
      version: 1,
      settings: { [storageKey]: storedValue },
    });
    expect(localStorage.getItem(storageKey)).toBe(storedValue);
  });
});

it("updates a mounted final-answer fold reader on import", () => {
  const { result } = renderHook(() => useFoldAssistantNarration());
  expect(result.current).toBe(false);

  act(() => {
    applyImportedSettings({
      version: 1,
      settings: { [FOLD_ASSISTANT_NARRATION_STORAGE_KEY]: "true" },
    });
  });
  expect(result.current).toBe(true);
});

it("updates mounted code blocks' word wrap on import", () => {
  const { result } = renderHook(() => useCodeBlockWordWrap());
  expect(result.current).toBe(true);

  act(() => {
    applyImportedSettings({
      version: 1,
      settings: { [CODE_BLOCK_WORD_WRAP_STORAGE_KEY]: "false" },
    });
  });
  expect(result.current).toBe(false);
});

it("carries hidden picker entries through export and import and tells an open picker", () => {
  writeHiddenPickerAgents(new Set(["polly"]));
  const exported = collectSettings()!;
  expect(exported.settings[HIDDEN_PICKER_AGENTS_STORAGE_KEY]).toBe('["polly"]');
  const listener = vi.fn();
  const unsubscribe = subscribeHiddenPickerAgents(listener);

  applyImportedSettings({ version: 1, settings: {} });
  expect(readHiddenPickerAgents().size).toBe(0);
  applyImportedSettings(exported);
  expect(readHiddenPickerAgents()).toEqual(new Set(["polly"]));
  expect(listener).toHaveBeenCalledTimes(2);
  unsubscribe();
});

it("carries project folder pagination through export and import and updates mounted readers", () => {
  localStorage.setItem(PROJECT_FOLDER_COLLAPSE_STORAGE_KEY, "false");
  localStorage.setItem(PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY, "3");
  const exported = collectSettings()!;
  expect(exported.settings[PROJECT_FOLDER_COLLAPSE_STORAGE_KEY]).toBe("false");
  expect(exported.settings[PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY]).toBe("3");
  const { result } = renderHook(() => [useProjectFolderCollapse(), useProjectFolderPageSize()]);
  expect(result.current).toEqual([false, 3]);

  act(() => {
    applyImportedSettings({ version: 1, settings: {} });
  });
  expect(localStorage.getItem(PROJECT_FOLDER_COLLAPSE_STORAGE_KEY)).toBeNull();
  expect(localStorage.getItem(PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY)).toBeNull();
  expect(result.current).toEqual([true, PROJECT_FOLDER_PAGE_SIZE]);
  act(() => {
    applyImportedSettings(exported);
  });
  expect(result.current).toEqual([false, 3]);
});

it.each([
  [
    "session-row quick actions",
    SESSION_ROW_QUICK_ACTIONS_STORAGE_KEY,
    "false",
    useSessionRowQuickActions,
    false,
    true,
  ],
  [
    "nested agents placement",
    NESTED_AGENTS_PLACEMENT_STORAGE_KEY,
    "title",
    useNestedAgentsPlacement,
    "title",
    "sidebar",
  ],
  [
    "Sourcegraph URL",
    SOURCEGRAPH_URL_STORAGE_KEY,
    "https://sourcegraph.example.com/",
    useSourcegraphUrl,
    "https://sourcegraph.example.com",
    null,
  ],
] as const)(
  "carries %s through export and import to a mounted reader",
  (_label, key, storedValue, usePreference, selected, fallback) => {
    localStorage.setItem(key, storedValue);
    const exported = collectSettings()!;
    expect(exported.settings[key]).toBe(storedValue);
    const { result } = renderHook(() => usePreference());
    expect(result.current).toBe(selected);

    act(() => {
      applyImportedSettings({ version: 1, settings: {} });
    });
    expect(result.current).toBe(fallback);
    act(() => {
      applyImportedSettings(exported);
    });
    expect(result.current).toBe(selected);
  },
);
