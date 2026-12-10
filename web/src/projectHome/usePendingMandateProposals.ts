// How many mandate proposals wait on the viewer, for the places they're accepted from.

import { useQuery } from "@tanstack/react-query";
import { factoryKeys, listMandateProposals } from "@/lib/factoryApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";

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
  const enabled = projectId !== null && canAccept && betaAvailable;
  const proposals = useQuery({
    queryKey: factoryKeys.mandateProposals(projectId ?? ""),
    queryFn: () => listMandateProposals(projectId as string),
    enabled,
    staleTime: 30_000,
    // A server without the proposal routes, or lost access, stops the retries and re-reads;
    // a passing failure keeps both.
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
    refetchInterval: (query) => (lastingRefusal(query.state.error) ? false : REFRESH_MS),
  });
  // A lasting refusal leaves nothing to count, even proposals read before it.
  if (!enabled || lastingRefusal(proposals.error)) return 0;
  return proposals.data?.items.length ?? 0;
}

function lastingRefusal(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

/** How a waiting count reads to assistive tech, after the entry point's own name. */
export function pendingProposalsLabel(count: number): string {
  return `, ${count} ${count === 1 ? "proposal" : "proposals"} waiting`;
}
