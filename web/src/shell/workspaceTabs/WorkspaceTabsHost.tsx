// The tabs sidebar as a session view or grid cell hosts it: the panel plus what the classic
// rail's host doesn't provide, which are the shell close question, ending a shell, and Back
// and Forward. Loaded on demand, so the classic sidebar never downloads it.

import { useCallback, useMemo, useSyncExternalStore } from "react";

import { useWarmSharedDiffWorkers } from "@/components/diff-review/sharedDiffWorkers";
import {
  tabsSidebarForwardedShortcuts,
  useBrowserForwardedChords,
} from "@/hooks/useBrowserForwardedChords";

import { useDeleteTerminal } from "@/hooks/useTerminals";
import { stepBrowserPageHistory, useBrowserPageHistory } from "@/lib/browserPageHistory";
import { supportsBrowserPageSteps } from "@/lib/nativeBridge";
import { useValueAfterDeferredRender } from "@/hooks/useValueAfterDeferredRender";
import type { TerminalInfo } from "@/lib/terminals";

import { CloseShellDialog } from "../CloseShellDialog";
import type { WorkspaceHistoryDirection } from "../workspaceCommands/model";
import { useWorkspaceHistoryCommands } from "../workspaceCommands/useWorkspaceHistoryCommands";
import { selectedBrowserViewId, stepsPage, withPageSteps } from "./browserPageSteps";
import { CloseShellsDialog } from "./CloseShellsDialog";
import { useAgentsTabAcrossTree } from "./useAgentsTabAcrossTree";
import { useTabsShellClose } from "./useTabsShellClose";
import { useWorkspaceHistory } from "./useWorkspaceHistory";
import { WorkspaceTabsPanel, type WorkspaceTabsPanelProps } from "./WorkspaceTabsPanel";
import { workspaceTabsSession } from "./workspaceTabsSessions";

const NO_FORWARDED_SHORTCUTS: readonly [] = [];

/** Whether the session has a closed tab to reopen. */
function useCanReopenTab(conversationId: string): boolean {
  const { store } = useMemo(() => workspaceTabsSession(conversationId), [conversationId]);
  return useSyncExternalStore(store.subscribe, () => store.snapshot().canReopen);
}

const noSubscription = () => () => {};

/** The browser view `conversationId`'s selected tab shows; null for none or another tab. */
function useSelectedBrowserViewId(conversationId: string | null): string | null {
  const store = useMemo(
    () => (conversationId === null ? null : workspaceTabsSession(conversationId).store),
    [conversationId],
  );
  return useSyncExternalStore(store?.subscribe ?? noSubscription, () =>
    store && conversationId !== null
      ? selectedBrowserViewId(conversationId, store.snapshot())
      : null,
  );
}

export type WorkspaceTabsHostProps = Omit<
  WorkspaceTabsPanelProps,
  "confirmCloseShell" | "confirmCloseShells" | "endShell" | "historyCommands" | "onHistoryGo"
> & {
  /** The session's terminals, which a shell tab's close ends. */
  terminals: readonly TerminalInfo[];
  /**
   * Whether this sidebar binds Back and Forward; one owner at a time, so a grid passes it
   * for its selected cell only. Defaults to true.
   */
  bindsHistory?: boolean;
};

export function WorkspaceTabsHost({
  terminals,
  bindsHistory = true,
  ...panelProps
}: WorkspaceTabsHostProps) {
  const { conversationId, onReveal } = panelProps;
  // Diffs finds the highlighting workers already started, rather than waiting for its own.
  useWarmSharedDiffWorkers();
  // Only the sidebar that binds history follows the chat on screen through its agent tree,
  // opening Agents once the chat it moved to has loaded.
  useAgentsTabAcrossTree(conversationId, panelProps.rootSessionId, {
    enabled: bindsHistory,
    ready: !(panelProps.pending ?? false),
  });
  // Going inert restyles everything in the rail, so a collapse takes it in a frame of its own,
  // after the toggle's. Leaving inert stays immediate, so what an expand focuses can take focus.
  const inertNow = panelProps.inert ?? false;
  const inertLater = useValueAfterDeferredRender(inertNow);
  // The sidebar names the shells a close couldn't end in one message of its own.
  const deleteTerminal = useDeleteTerminal(conversationId, { reportsFailure: false });
  const { mutateAsync: deleteTerminalAsync } = deleteTerminal;
  const shellClose = useTabsShellClose({
    sessionId: conversationId,
    terminals,
    deleteTerminal: deleteTerminalAsync,
  });

  const historySessionId = bindsHistory ? conversationId : null;
  const history = useWorkspaceHistory(historySessionId);
  const { go: goInHistory } = history;
  // On a browser tab, Back and Forward step its page first, where the shell can.
  const pageViewId = useSelectedBrowserViewId(historySessionId);
  const page = useBrowserPageHistory(pageViewId);
  const shellStepsPages = supportsBrowserPageSteps();
  const facts = useMemo(
    () => withPageSteps(history.facts, page, shellStepsPages),
    [history.facts, page, shellStepsPages],
  );
  // Back and Forward work while the sidebar is closed, opening it first.
  const go = useCallback(
    (direction: WorkspaceHistoryDirection) => {
      onReveal?.();
      if (pageViewId !== null && stepsPage(direction, page, shellStepsPages)) {
        void stepBrowserPageHistory(pageViewId, direction);
        return;
      }
      goInHistory(direction);
    },
    [onReveal, goInHistory, pageViewId, page, shellStepsPages],
  );
  const historyCommands = useWorkspaceHistoryCommands({
    conversationId: historySessionId,
    facts,
    go,
  });
  // A focused browser page hands its app chords to the sidebar that binds history, one per window.
  const canReopen = useCanReopenTab(conversationId);
  // A drawer and a grid cell never fill the window, so their pages keep ⇧⌘F.
  const canFullScreen = panelProps.placement !== "drawer" && !panelProps.contained;
  useBrowserForwardedChords(
    bindsHistory ? tabsSidebarForwardedShortcuts(canReopen, canFullScreen) : NO_FORWARDED_SHORTCUTS,
  );
  const historyProps = useMemo(
    () => (bindsHistory ? { historyCommands, onHistoryGo: go } : {}),
    [bindsHistory, historyCommands, go],
  );

  return (
    <>
      <WorkspaceTabsPanel
        {...panelProps}
        {...historyProps}
        inert={inertNow && inertLater}
        inertPending={inertNow && !inertLater}
        confirmCloseShell={shellClose.confirmCloseShell}
        confirmCloseShells={shellClose.confirmCloseShells}
        endShell={shellClose.endShell}
      />
      <CloseShellsDialog
        open={(shellClose.question?.count ?? 0) > 1}
        shellLabels={shellClose.question?.label ?? null}
        shellCount={shellClose.question?.count ?? 0}
        onCancel={() => shellClose.answerQuestion(false)}
        onConfirm={() => shellClose.answerQuestion(true)}
      />
      <CloseShellDialog
        open={shellClose.question !== null && shellClose.question.count === 1}
        shellLabel={shellClose.question?.label ?? null}
        busy={shellClose.question?.busy}
        onCancel={() => shellClose.answerQuestion(false)}
        onConfirm={() => shellClose.answerQuestion(true)}
      />
    </>
  );
}

export default WorkspaceTabsHost;
