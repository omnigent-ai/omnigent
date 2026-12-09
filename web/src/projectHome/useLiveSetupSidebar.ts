import { useEffect } from "react";
import { isLiveSetup, setupWaiting, useOwnersPendingSetup } from "./SetupProposalReview";

/** The proposal the Team panel last opened itself for, per project, for this browser tab. */
function openedFor(projectId: string): string | null {
  try {
    return sessionStorage.getItem(`omnigent.liveSetupOpened.${projectId}`);
  } catch {
    return null;
  }
}

function markOpened(projectId: string, proposalId: string): void {
  try {
    sessionStorage.setItem(`omnigent.liveSetupOpened.${projectId}`, proposalId);
  } catch {
    // Without storage it may open again after a reload, which is harmless.
  }
}

/**
 * Brings the Lead's live setup into view in the Team panel, the one place it shows.
 *
 * The panel opens once for each new proposal from the Lead, when it opens the setup and
 * when it sends new parts, unless another tool is open or the screen is a phone's. If the
 * owner closes it, it stays closed until the Lead sends something new.
 *
 * :returns: How many proposed parts wait for the owner, for the rail's Team icon.
 */
export function useLiveSetupSidebar(
  projectId: string | null,
  {
    teamOpen,
    otherOpen,
    phone,
    openTeam,
  }: { teamOpen: boolean; otherOpen: boolean; phone: boolean; openTeam: () => void },
): number {
  const pending = useOwnersPendingSetup(projectId);
  const liveId = pending !== null && isLiveSetup(pending) ? pending.id : null;
  useEffect(() => {
    if (projectId === null || liveId === null || phone) return;
    if (openedFor(projectId) === liveId) return;
    markOpened(projectId, liveId);
    if (!teamOpen && !otherOpen) openTeam();
  }, [projectId, liveId, phone, teamOpen, otherOpen, openTeam]);
  return pending === null ? 0 : setupWaiting(pending);
}
