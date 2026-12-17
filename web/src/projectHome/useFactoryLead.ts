import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError } from "@/lib/apiError";
import {
  factoryKeys,
  type IdentityPage,
  type IdentitySessionStart,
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

// identity_sessions.py also uses runner_unavailable for failures that won't finish in the background.
const STILL_STARTING = "still starting";

function isStillStarting(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.code === "runner_unavailable" &&
    error.message.includes(STILL_STARTING)
  );
}

/**
 * Starts a project's Lead session by project id. The roster is refetched before the start
 * settles, so a surface that waits on it sees the new session as soon as it stops waiting.
 */
export function useStartFactoryLead() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: LEAD_START_KEY,
    retry: false,
    mutationFn: async (projectId: string) => {
      const start = () => startIdentitySession(projectId, LEAD_IDENTITY_ID);
      const started = await start().catch((error) => {
        if (!isStillStarting(error)) throw error;
        return start();
      });
      await queryClient.invalidateQueries({ queryKey: factoryKeys.identities(projectId) });
      const roster = queryClient.getQueryData<IdentityPage>(factoryKeys.identities(projectId));
      return (
        started?.session_id ||
        roster?.data.find((role) => role.is_lead)?.active_session_id ||
        undefined
      );
    },
  });
}

/**
 * The Lead's session from a fresh roster read, starting one when it has none. It counts as a
 * Lead start, so the Lead request waits out the read as well as any start, and opens the chat
 * on the same session this resolves to.
 */
export function useFactoryLeadSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: LEAD_START_KEY,
    mutationFn: async (projectId: string): Promise<IdentitySessionStart> => {
      const roster = await queryClient.fetchQuery({
        queryKey: factoryKeys.identities(projectId),
        queryFn: () => listIdentities(projectId),
        staleTime: 0,
      });
      const live = roster.data.find((identity) => identity.is_lead)?.active_session_id;
      if (live) return { identity_id: LEAD_IDENTITY_ID, session_id: live, created: false };
      const started = await startIdentitySession(projectId, LEAD_IDENTITY_ID);
      await queryClient.invalidateQueries({ queryKey: factoryKeys.identities(projectId) });
      return started;
    },
  });
}

/** Whether a Lead start for *projectId* is running, and the last one's error. */
export function useFactoryLeadStart(projectId: string): {
  starting: boolean;
  info: string | null;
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
  const error = last?.status === "error" && last.error instanceof Error ? last.error : null;
  const info = isStillStarting(error) ? "The Lead is still starting" : null;
  return {
    starting: starts.some((start) => start.status === "pending"),
    info,
    error: info ? null : error,
  };
}
