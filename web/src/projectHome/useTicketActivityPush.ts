import { useEffect, useLayoutEffect, useState } from "react";
import { useQueryClient, type QueryClient, type QueryFilters } from "@tanstack/react-query";
import { factoryKeys, type TicketSignOffs } from "@/lib/factoryApi";
import { factoryUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { showFactoryProject, watchTicketActivity } from "@/lib/ticketActivityUpdates";

/** A membership change can invalidate a decision without advancing the ticket. */
export function refreshApprovalDecisions(
  client: QueryClient,
  projectId: string,
  membership?: string | null,
) {
  const filter: QueryFilters = {
    queryKey: ["factory", projectId, "ticket"],
    predicate: (query) => {
      if (query.queryKey[4] !== "sign-offs") return false;
      const current = (query.state.data as TicketSignOffs | undefined)?.membership;
      return membership === undefined
        ? current != null || !query.state.data
        : membership !== current;
    },
  };
  // An initial request with no cached data would otherwise be reused on invalidation.
  void client.cancelQueries(filter).then(() => client.invalidateQueries(filter));
}

/** Set the board route before its ticket effects subscribe. */
export function useFactoryUpdatesProject(projectId: string | null) {
  const info = useServerInfo();
  const enabled = info !== "loading" && info.factory_project_updates === true;
  useLayoutEffect(() => {
    if (!enabled || !projectId) return;
    return showFactoryProject(projectId);
  }, [enabled, projectId]);
}

interface PushState {
  key: string;
  position: number | null;
  live: boolean;
  removed: boolean;
}

/** A socket is healthy for a ticket only after that ticket's watch is acknowledged. */
export function useTicketActivityPush(projectId: string, ticketId: string, enabled: boolean) {
  const client = useQueryClient();
  const key = `${projectId}:${ticketId}`;
  const [state, setState] = useState<PushState>({
    key,
    position: null,
    live: false,
    removed: false,
  });
  useEffect(() => {
    setState({ key: `${projectId}:${ticketId}`, position: null, live: false, removed: false });
    if (!enabled) return;
    const stopStatus = factoryUpdatesSocket.subscribeStatus(() => {
      if (!factoryUpdatesSocket.isConnected()) setState((current) => ({ ...current, live: false }));
    });
    const stopWatch = watchTicketActivity(
      { project_id: projectId, ticket_id: ticketId },
      (frame) => {
        if (frame.type === "snapshot" || frame.type === "ticket_subscriptions_reset") {
          setState((current) => ({ ...current, live: false }));
        } else if (
          (frame.type === "ticket_activity" || frame.type === "ticket_removed") &&
          frame.project_id === projectId &&
          frame.ticket_id === ticketId
        ) {
          if (frame.type === "ticket_removed") {
            // Activity can be mounted without the ticket panel.
            client.removeQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
            setState((current) => ({ ...current, live: false, removed: true }));
          } else if (Number.isSafeInteger(frame.position) && frame.position >= 0) {
            if (frame.approval_membership !== undefined)
              refreshApprovalDecisions(client, projectId, frame.approval_membership);
            setState((current) => ({
              ...current,
              position: Math.max(current.position ?? -1, frame.position),
              live: true,
              removed: false,
            }));
          }
        }
      },
    );
    return () => {
      stopWatch();
      stopStatus();
    };
  }, [projectId, ticketId, enabled, client]);
  return state.key === key ? state : { key, position: null, live: false, removed: false };
}
