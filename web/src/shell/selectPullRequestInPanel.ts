import type { QueryClient } from "@tanstack/react-query";
import type { PullRequestLifecycle } from "@/lib/pullRequestStatus";
import type { PullRequestSubtab } from "./PullRequestPanel";

export interface PullRequestPanelView {
  selected?: string;
  showingDetails: boolean;
  subtab: PullRequestSubtab;
  /** Unset shows every PR in the list. */
  statusFilter?: PullRequestLifecycle;
}

export function selectPullRequestInPanel(
  queryClient: QueryClient,
  conversationId: string,
  prUrl: string,
) {
  queryClient.setQueryData<PullRequestPanelView>(
    ["pull-request-panel-view", conversationId],
    (current) => ({ ...current, selected: prUrl, showingDetails: true, subtab: "summary" }),
  );
}
