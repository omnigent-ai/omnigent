import { useEffect, useLayoutEffect, useState } from "react";
import { useQueryClient, type QueryClient, type QueryFilters } from "@tanstack/react-query";
import { factoryKeys, getTicket, type Ticket, type TicketSignOffs } from "@/lib/factoryApi";
import {
  factoryUpdatesSocket,
  sessionUpdatesSocket,
  type SessionUpdatesFrame,
} from "@/lib/sessionUpdatesSocket";
import { isFeatureEnabled } from "@/lib/capabilities";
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

/** Keep the displayed board's route and optional push subscription together. */
export function useFactoryUpdatesProject(
  projectId: string | null,
  visible = true,
  statusEnabled = false,
) {
  const info = useServerInfo();
  const client = useQueryClient();
  const enabled = info !== "loading" && info.factory_project_updates === true;
  const push = visible && isFeatureEnabled(info, "factory_board_push");
  useLayoutEffect(() => {
    if (!enabled || !projectId) return;
    if (!push) return showFactoryProject(projectId);
    let timer: ReturnType<typeof setTimeout> | undefined;
    let pending: Set<string> | null | undefined;
    let flushing = false;
    let disposed = false;
    let acknowledged = false;
    const sessionFacts = new Map<string, string>();
    const pages = (data: unknown): Ticket[] =>
      (data as { pages?: { tickets?: Ticket[] }[] } | undefined)?.pages?.flatMap(
        (page) => page.tickets ?? [],
      ) ?? [];
    const arm = () => {
      if (timer === undefined && !flushing) timer = setTimeout(() => void flush(), 1000);
    };
    const schedule = (ids: string[] | null) => {
      if (ids === null) pending = null;
      else if (pending !== null) {
        pending ??= new Set();
        for (const id of ids) {
          pending.add(id);
          if (pending.size > 50) {
            pending = null;
            break;
          }
        }
      }
      arm();
    };
    const flush = async () => {
      timer = undefined;
      const ids = pending;
      pending = undefined;
      flushing = true;
      try {
        const changes =
          ids == null
            ? []
            : await Promise.allSettled([...ids].map((id) => getTicket(projectId, id)));
        if (disposed) return;
        const all = ids == null || changes.some((result) => result.status === "rejected");
        const stages = new Set(
          changes.flatMap((result) =>
            result.status === "fulfilled" ? [result.value.stage_id] : [],
          ),
        );
        const filter: QueryFilters = {
          queryKey: factoryKeys.board(projectId),
          predicate: (query) => {
            if (all) return true;
            const kindIndex = factoryKeys.boardView(projectId, null, {}).length;
            if (query.queryKey[kindIndex] !== "lane") return true;
            return (
              stages.has(String(query.queryKey[kindIndex + 1])) ||
              pages(query.state.data).some((ticket) => ids?.has(ticket.id))
            );
          },
        };
        await client.cancelQueries(filter);
        if (!disposed) await client.invalidateQueries(filter, { cancelRefetch: false });
      } finally {
        flushing = false;
        if (!disposed && pending !== undefined) arm();
      }
    };
    const onFrame = (frame: SessionUpdatesFrame) => {
      if (frame.type === "snapshot" && !acknowledged) {
        acknowledged = true;
        schedule(null);
      } else if (
        frame.type === "board_ticket_changed" &&
        frame.project_id === projectId &&
        (frame.ticket_ids === null ||
          (Array.isArray(frame.ticket_ids) &&
            frame.ticket_ids.length <= 50 &&
            frame.ticket_ids.every((id) => typeof id === "string")))
      ) {
        schedule(frame.ticket_ids);
      }
    };
    const stopStatus = factoryUpdatesSocket.subscribeStatus(() => {
      if (!factoryUpdatesSocket.isConnected()) acknowledged = false;
    });
    const stopSessions = statusEnabled
      ? sessionUpdatesSocket.subscribe((frame) => {
          if (
            !(["changed", "snapshot", "removed", "access_changed"] as string[]).includes(frame.type)
          )
            return;
          const loaded = client
            .getQueryCache()
            .findAll({ queryKey: factoryKeys.board(projectId) })
            .flatMap((query) => pages(query.state.data));
          const linked = new Set(
            loaded.flatMap(
              (ticket) => ticket.card_status?.agents?.map((agent) => agent.session_id) ?? [],
            ),
          );
          for (const id of sessionFacts.keys()) if (!linked.has(id)) sessionFacts.delete(id);
          const ids =
            frame.type === "changed" || frame.type === "snapshot"
              ? frame.items.flatMap((item) => {
                  if (!linked.has(item.id)) return [];
                  const facts = JSON.stringify([
                    item.status,
                    item.pending_elicitations_count,
                    item.background_work_running,
                    item.blocked_on,
                    item.runner_online,
                    item.host_online,
                    item.archived,
                    item.title,
                    item.agent_name,
                    item.permission_level,
                    item.labels,
                  ]);
                  if (sessionFacts.get(item.id) === facts) return [];
                  sessionFacts.set(item.id, facts);
                  return [item.id];
                })
              : frame.type === "removed" || frame.type === "access_changed"
                ? frame.ids
                : [];
          if (!ids.length) return;
          const sessions = new Set(ids);
          const tickets = loaded
            .filter((ticket) =>
              ticket.card_status?.agents?.some((agent) => sessions.has(agent.session_id)),
            )
            .map((ticket) => ticket.id);
          if (tickets.length) schedule(tickets);
        })
      : () => {};
    const stop = showFactoryProject(projectId, onFrame);
    return () => {
      disposed = true;
      clearTimeout(timer);
      stopSessions();
      stopStatus();
      stop();
    };
  }, [client, enabled, projectId, push, statusEnabled]);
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
