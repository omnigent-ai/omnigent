// Back and Forward on a browser tab step its page's own history first, like a browser's, and
// the workspace's once the page can't go further that way. Only on a shell that can step a
// page from outside it and says where it can; elsewhere they step the workspace as before.

import { browserViewId } from "@/lib/browserTabs";
import type { BrowserPageNavState } from "@/lib/nativeBridge";

import type { WorkspaceHistoryDirection, WorkspaceHistoryFacts } from "../workspaceCommands/model";
import { isUnknownTab, type WorkspaceTabRecord } from "./workspaceTab";
import type { WorkspaceTabsSnapshot } from "./workspaceTabsStore";

/** Where a page step lands, as the arrows and ⌘K name it. */
export const PAGE_STEP_TARGETS = { back: "the previous page", forward: "the next page" } as const;

/** The browser view the selected tab shows, or null when it isn't a browser tab. */
export function selectedBrowserViewId(
  conversationId: string,
  snapshot: Pick<WorkspaceTabsSnapshot, "tabs" | "selectedTabId"> | null,
): string | null {
  if (!snapshot || snapshot.selectedTabId === null) return null;
  const tab: WorkspaceTabRecord | undefined = snapshot.tabs.find(
    (candidate) => candidate.id === snapshot.selectedTabId,
  );
  if (!tab || isUnknownTab(tab) || tab.binding?.kind !== "browser-view") return null;
  return browserViewId(conversationId, tab.binding.viewKey);
}

/** Whether `direction` steps the page rather than the workspace. */
export function stepsPage(
  direction: WorkspaceHistoryDirection,
  page: BrowserPageNavState | undefined,
  shellStepsPages: boolean,
): boolean {
  if (!shellStepsPages || !page) return false;
  return direction === "back" ? page.canGoBack : page.canGoForward;
}

/** The workspace's facts with each step the page takes landing on its page instead. */
export function withPageSteps(
  facts: WorkspaceHistoryFacts | null,
  page: BrowserPageNavState | undefined,
  shellStepsPages: boolean,
): WorkspaceHistoryFacts | null {
  if (!facts) return facts;
  const stepFor = (direction: WorkspaceHistoryDirection) =>
    stepsPage(direction, page, shellStepsPages)
      ? { target: PAGE_STEP_TARGETS[direction], waitingForPage: false, inPage: true }
      : facts[direction];
  const back = stepFor("back");
  const forward = stepFor("forward");
  return back === facts.back && forward === facts.forward ? facts : { back, forward };
}
