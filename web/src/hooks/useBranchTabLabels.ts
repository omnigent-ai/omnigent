import { useQueries } from "@tanstack/react-query";

import { sessionQueryOptions } from "@/hooks/useSession";
import { branchName } from "@/shell/SidebarBranchRows";

// Set by the server when a role is branched; see the branch route.
const BRANCH_NUMBER_LABEL = "omnigent.project_branch_number";
const BRANCH_ROLE_LABEL = "omnigent.project_branch_role";

/** Labels the rail's side-chat tabs that are a role's branches, e.g. "Lead · 01 · Branch". */
export function useBranchTabLabels(tabIds: readonly string[]): Record<string, string> {
  const snapshots = useQueries({ queries: tabIds.map((tabId) => sessionQueryOptions(tabId)) });
  const labels: Record<string, string> = {};
  tabIds.forEach((tabId, index) => {
    const sessionLabels = snapshots[index]?.data?.labels;
    const number = Number(sessionLabels?.[BRANCH_NUMBER_LABEL]);
    const role = sessionLabels?.[BRANCH_ROLE_LABEL];
    if (role && Number.isInteger(number) && number > 0) {
      labels[tabId] = `${branchName(role, number)} · Branch`;
    }
  });
  return labels;
}
