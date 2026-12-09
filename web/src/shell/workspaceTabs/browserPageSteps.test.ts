import { describe, expect, it } from "vitest";

import { browserViewId } from "@/lib/browserTabs";

import type { WorkspaceHistoryFacts } from "../workspaceCommands/model";
import {
  PAGE_STEP_TARGETS,
  selectedBrowserViewId,
  stepsPage,
  withPageSteps,
} from "./browserPageSteps";
import type { WorkspaceTab } from "./workspaceTab";

const FACTS: WorkspaceHistoryFacts = {
  back: { target: "Files", waitingForPage: false },
  forward: { target: null, waitingForPage: false },
};
const BOTH_WAYS = { canGoBack: true, canGoForward: true };

describe("stepsPage", () => {
  it.each([
    ["back", { canGoBack: true, canGoForward: false }, true, true],
    ["forward", { canGoBack: true, canGoForward: false }, true, false],
    ["back", { canGoBack: false, canGoForward: true }, true, false],
    ["forward", { canGoBack: false, canGoForward: true }, true, true],
    ["back", BOTH_WAYS, false, false],
    ["back", undefined, true, false],
  ] as const)(
    "%s with %j on a shell that steps pages: %s → %s",
    (direction, page, shell, expected) => {
      expect(stepsPage(direction, page, shell)).toBe(expected);
    },
  );
});

describe("withPageSteps", () => {
  it("names the page for each way the page can step", () => {
    expect(withPageSteps(FACTS, { canGoBack: true, canGoForward: false }, true)).toEqual({
      back: { target: PAGE_STEP_TARGETS.back, waitingForPage: false, inPage: true },
      forward: FACTS.forward,
    });
    expect(withPageSteps(FACTS, BOTH_WAYS, true)?.forward.target).toBe(PAGE_STEP_TARGETS.forward);
  });

  it("keeps the workspace's own facts where the page can't step or the shell can't", () => {
    expect(withPageSteps(FACTS, { canGoBack: false, canGoForward: false }, true)).toBe(FACTS);
    expect(withPageSteps(FACTS, BOTH_WAYS, false)).toBe(FACTS);
    expect(withPageSteps(FACTS, undefined, true)).toBe(FACTS);
    expect(withPageSteps(null, BOTH_WAYS, true)).toBeNull();
  });
});

describe("selectedBrowserViewId", () => {
  const web: WorkspaceTab = {
    id: "t-web",
    place: { kind: "web" },
    binding: { kind: "browser-view", viewKey: "two" },
  } as WorkspaceTab;
  const files: WorkspaceTab = { id: "t-files", place: { kind: "files" } } as WorkspaceTab;

  it("is the selected browser tab's view", () => {
    expect(selectedBrowserViewId("conv_a", { tabs: [files, web], selectedTabId: "t-web" })).toBe(
      browserViewId("conv_a", "two"),
    );
  });

  it("is null for another tab, no selection or no tabs", () => {
    expect(selectedBrowserViewId("conv_a", { tabs: [files, web], selectedTabId: "t-files" })).toBe(
      null,
    );
    expect(selectedBrowserViewId("conv_a", { tabs: [files, web], selectedTabId: null })).toBeNull();
    expect(selectedBrowserViewId("conv_a", null)).toBeNull();
  });
});
