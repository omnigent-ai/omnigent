// How many mandate proposals wait on the viewer, for the places they're accepted from.

import { useQuery } from "@tanstack/react-query";
import { factoryKeys, listMandateProposals } from "@/lib/factoryApi";
import { isReplacedProposal } from "@/lib/mandateProposals";
import { isLastingRefusal, isRetryableRequestError } from "@/lib/queryRetry";

/** Proposals arrive from agents with no live event, so the count re-reads this often. */
const REFRESH_MS = 60_000;

/**
 * None unless the viewer can accept them (a Manager or the owner) on a project with beta. It
 * shares the Mandate dialog's list, so accepting or dismissing there clears it.
 */
export function usePendingMandateProposals(
  projectId: string | null,
  canAccept: boolean,
  betaAvailable: boolean,
): number {
  return usePendingMandateProposalsState(projectId, canAccept, betaAvailable).count;
}

/**
 * The waiting count, and whether it's known yet: a first read still on its way, or failing for
 * now, leaves it unknown. A lasting refusal, such as a server without the routes, counts none.
 * A replaced proposal can only be dismissed, so it isn't counted, though the dialog lists it.
 */
export function usePendingMandateProposalsState(
  projectId: string | null,
  canAccept: boolean,
  betaAvailable: boolean,
): { count: number; known: boolean } {
  const enabled = projectId !== null && canAccept && betaAvailable;
  const proposals = useQuery({
    queryKey: factoryKeys.mandateProposals(projectId ?? ""),
    queryFn: () => listMandateProposals(projectId as string),
    enabled,
    staleTime: 30_000,
    // A server without the proposal routes, or lost access, stops the retries and re-reads;
    // a passing failure keeps both.
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
    refetchInterval: (query) => (isLastingRefusal(query.state.error) ? false : REFRESH_MS),
  });
  // A lasting refusal leaves nothing to count, even proposals read before it.
  if (!enabled || isLastingRefusal(proposals.error)) return { count: 0, known: true };
  const items = proposals.data?.items ?? [];
  return {
    count: items.filter((item) => !isReplacedProposal(item, items)).length,
    known: proposals.data !== undefined,
  };
}

/** How a waiting count reads to assistive tech, after the entry point's own name. */
export function pendingProposalsLabel(count: number): string {
  return `, ${count} ${count === 1 ? "proposal" : "proposals"} waiting`;
}
