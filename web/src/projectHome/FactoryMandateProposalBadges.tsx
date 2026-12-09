// Marks the places a waiting mandate proposal can be accepted from, for the people who can.

import { useQuery } from "@tanstack/react-query";
import { factoryKeys, listMandateProposals } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";

/** Proposals arrive from agents with no live event, so the count re-reads this often. */
const REFRESH_MS = 60_000;

/**
 * How many mandate proposals wait on the viewer: none unless they can accept them (a Manager or
 * the owner) on a project with beta. It shares the Mandate dialog's list, so accepting or
 * dismissing there clears it.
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
    // A server without the proposal routes, or a failing one, stops the re-reads.
    refetchInterval: (query) => (query.state.error ? false : REFRESH_MS),
  });
  return enabled ? (proposals.data?.items.length ?? 0) : 0;
}

/** The waiting count beside an entry point, in the Inbox counter's shape. */
export function PendingProposalCount({ count, className }: { count: number; className?: string }) {
  if (count === 0) return null;
  return (
    <>
      <span
        aria-hidden
        data-testid="mandate-proposal-count"
        className={cn(
          "inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-primary px-1 text-[0.75em] font-medium text-primary-foreground tabular-nums",
          className,
        )}
      >
        {count}
      </span>
      <span className="sr-only">{pendingProposalsLabel(count)}</span>
    </>
  );
}

/** A corner dot on an icon button whose menu leads to a waiting proposal. */
export function PendingProposalDot({ show }: { show: boolean }) {
  if (!show) return null;
  return (
    <span
      aria-hidden
      data-testid="mandate-proposal-dot"
      className="absolute top-0.5 right-0.5 size-1.5 rounded-full bg-primary"
    />
  );
}

/** How a waiting count reads to assistive tech, after the entry point's own name. */
export function pendingProposalsLabel(count: number): string {
  return `, ${count} ${count === 1 ? "proposal" : "proposals"} waiting`;
}
