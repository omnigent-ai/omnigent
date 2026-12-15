import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  factoryKeys,
  LEAD_IDENTITY_ID,
  listIdentities,
  startIdentitySession,
} from "@/lib/factoryApi";

/** The project's Lead identity, shared by every Factory surface that needs it. */
export function useFactoryLead(projectId: string, enabled = true) {
  const identities = useQuery({
    // The header, Team panel and board must agree on the same current roster.
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
    enabled,
  });
  return {
    ...identities,
    lead: identities.data?.data.find((identity) => identity.is_lead) ?? null,
  };
}

const LEAD_START_KEY = ["factory", "lead-start"] as const;

/**
 * Starts a project's Lead session by project id. The roster is refetched before the start
 * settles, so a surface that waits on it sees the new session as soon as it stops waiting.
 */
export function useStartFactoryLead() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: LEAD_START_KEY,
    mutationFn: async (projectId: string) => {
      const started = await startIdentitySession(projectId, LEAD_IDENTITY_ID);
      await queryClient.invalidateQueries({ queryKey: factoryKeys.identities(projectId) });
      return started;
    },
  });
}

/** Whether a `useStartFactoryLead` start for *projectId* is running, and the last one's error. */
export function useFactoryLeadStart(projectId: string): {
  starting: boolean;
  error: Error | null;
} {
  const starts = useMutationState({
    filters: {
      mutationKey: LEAD_START_KEY,
      predicate: (mutation) => mutation.state.variables === projectId,
    },
    select: (mutation) => mutation.state,
  });
  const last = starts.at(-1);
  return {
    starting: starts.some((start) => start.status === "pending"),
    error: last?.status === "error" && last.error instanceof Error ? last.error : null,
  };
}
