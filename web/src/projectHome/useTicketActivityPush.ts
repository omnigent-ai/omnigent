import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { factoryKeys } from "@/lib/factoryApi";
import { factoryUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { observeTicketIncarnation } from "./ticketActivityPages";
import { watchTicketActivity } from "@/lib/ticketActivityUpdates";

interface PushState {
  key: string;
  position: number | null;
  incarnation: string | null;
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
    incarnation: null,
    live: false,
    removed: false,
  });
  useEffect(() => {
    setState({
      key: `${projectId}:${ticketId}`,
      position: null,
      incarnation: null,
      live: false,
      removed: false,
    });
    let incarnation: string | null = null;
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
            incarnation = null;
            setState((current) => ({
              ...current,
              position: null,
              incarnation: null,
              live: false,
              removed: true,
            }));
          } else if (Number.isSafeInteger(frame.position) && frame.position >= 0) {
            const nextIncarnation =
              typeof frame.incarnation === "string" ? frame.incarnation : incarnation;
            const replaced = nextIncarnation !== incarnation;
            if (replaced && typeof frame.incarnation === "string") {
              observeTicketIncarnation(client, projectId, ticketId, frame.incarnation);
            }
            incarnation = nextIncarnation;
            setState((current) => ({
              ...current,
              position: replaced
                ? frame.position
                : Math.max(current.position ?? -1, frame.position),
              incarnation: nextIncarnation,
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
  return state.key === key
    ? state
    : { key, position: null, incarnation: null, live: false, removed: false };
}
