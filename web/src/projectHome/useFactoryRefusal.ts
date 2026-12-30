import { useCallback, useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { factoryKeys, type TicketGroup } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

/**
 * Unsupported board responses require fresh capabilities from settings. A server that predates
 * a Kind or Assignee group refuses its name with a 422.
 */
export function useReportRefusal(error: Error | null, onRefused: () => void, group: TicketGroup) {
  useEffect(() => {
    if (
      error instanceof ApiError &&
      (error.status === 409 || (group !== "owner" && error.status === 422))
    )
      onRefused();
  }, [error, onRefused, group]);
}

/** Coalesce a burst of refusals and replace settings reads that may predate it. */
export function useRefreshSettingsOnRefusal(projectId: string) {
  const queryClient = useQueryClient();
  const [refused, setRefused] = useState(false);
  const onRefused = useCallback(() => setRefused(true), []);
  useEffect(() => {
    if (!refused) return;
    // Replace any settings read in flight: it may predate the refusal.
    void queryClient
      .invalidateQueries({ queryKey: factoryKeys.settings(projectId) })
      .finally(() => setRefused(false));
  }, [refused, projectId, queryClient]);
  return onRefused;
}
