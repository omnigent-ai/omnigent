import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useQueryClient, type QueryClient, type QueryFilters } from "@tanstack/react-query";
import { factoryKeys, type Ticket, type TicketSignOffs } from "@/lib/factoryApi";
import {
  factoryUpdatesSocket,
  sessionUpdatesSocket,
  type SessionUpdatesFrame,
} from "@/lib/sessionUpdatesSocket";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  showFactoryProject,
  watchFactoryBoard,
  watchProjectSettings,
  watchTicketActivity,
} from "@/lib/ticketActivityUpdates";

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

interface BoardChange {
  id: string;
  stage_id: string | null;
}

/** Set the board route and retain its optional push subscription. */
export function useFactoryUpdatesProject(
  projectId: string | null,
  visible = true,
  statusEnabled = false,
) {
  const info = useServerInfo();
  const client = useQueryClient();
  const enabled = info !== "loading" && info.factory_project_updates === true;
  const [boardAck, setBoardAck] = useState<string | null>(null);
  const [tabVisible, setTabVisible] = useState(document.visibilityState !== "hidden");
  const wasHidden = useRef(false);
  const pushEnabled = enabled && isFeatureEnabled(info, "factory_board_push");
  const push = visible && tabVisible && pushEnabled;
  useLayoutEffect(() => {
    const changed = () => {
      const showing = document.visibilityState !== "hidden";
      if (!showing) wasHidden.current = true;
      setTabVisible(showing);
    };
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, []);
  useLayoutEffect(() => {
    if (!enabled || !projectId) return;
    return showFactoryProject(projectId);
  }, [enabled, projectId]);
  useLayoutEffect(() => {
    setBoardAck(null);
    if (!enabled || !projectId) return;
    if (!push) {
      if (pushEnabled && (!visible || !tabVisible)) wasHidden.current = true;
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    let pending: Map<string, string | null> | null | undefined;
    let flushing = false;
    let disposed = false;
    const sessionFacts = new Map<string, string>();
    const pages = (data: unknown): Ticket[] =>
      (data as { pages?: { tickets?: Ticket[] }[] } | undefined)?.pages?.flatMap(
        (page) => page.tickets ?? [],
      ) ?? [];
    const arm = () => {
      if (timer === undefined && !flushing) timer = setTimeout(() => void flush(), 1000);
    };
    const schedule = (tickets: BoardChange[] | null, authoritative = true) => {
      if (document.visibilityState === "hidden") return;
      if (
        tickets === null ||
        tickets.length > 5 ||
        tickets.some((ticket) => ticket.stage_id === null)
      )
        pending = null;
      else if (pending !== null) {
        pending ??= new Map();
        for (const ticket of tickets) {
          if (
            authoritative &&
            pending.has(ticket.id) &&
            pending.get(ticket.id) !== ticket.stage_id
          ) {
            pending = null;
            break;
          }
          if (authoritative || !pending.has(ticket.id)) pending.set(ticket.id, ticket.stage_id);
          if (pending.size > 5) {
            pending = null;
            break;
          }
        }
      }
      arm();
    };
    const flush = async () => {
      timer = undefined;
      const changes = pending;
      pending = undefined;
      flushing = true;
      try {
        if (disposed || document.visibilityState === "hidden") return;
        if (changes == null) {
          const filter = { queryKey: factoryKeys.board(projectId) };
          await client.cancelQueries(filter);
          if (!disposed) await client.invalidateQueries(filter, { cancelRefetch: false });
          return;
        }
        const ids = new Set(changes.keys());
        const stages = new Set(changes.values());
        const kindIndex = factoryKeys.boardView(projectId, null, {}).length;
        // A pending page can contain a source ticket that isn't cached yet.
        const interruptedKeys = new Set(
          client
            .getQueryCache()
            .findAll({
              queryKey: factoryKeys.board(projectId),
              predicate: (query) =>
                query.queryKey[kindIndex] === "lane" && query.state.fetchStatus !== "idle",
            })
            .map((query) => query.queryHash),
        );
        const filter: QueryFilters = {
          queryKey: factoryKeys.board(projectId),
          // Kind-filtered and grouped views refresh whole; their lane keys sit farther along.
          predicate: (query) =>
            query.queryKey[kindIndex] === "kind" ||
            query.queryKey[kindIndex] === "group" ||
            query.queryKey[kindIndex] === "summary" ||
            (query.queryKey[kindIndex] === "lane" &&
              (interruptedKeys.has(query.queryHash) ||
                stages.has(String(query.queryKey[kindIndex + 1])) ||
                pages(query.state.data).some((ticket) => ids.has(ticket.id)))),
        };
        await client.cancelQueries(filter);
        if (disposed) return;
        // Infinite queries rebuild every loaded page with fresh cursors after membership shifts.
        await client.invalidateQueries(filter, { cancelRefetch: false });
      } finally {
        flushing = false;
        if (!disposed && pending !== undefined) arm();
      }
    };
    let acknowledged = false;
    if (wasHidden.current) {
      wasHidden.current = false;
      schedule(null);
    }
    const onFrame = (frame: SessionUpdatesFrame) => {
      if (document.visibilityState === "hidden") return;
      if (frame.type === "board_subscribed" && frame.project_id === projectId) {
        setBoardAck(frame.active === true ? projectId : null);
        if (frame.active && !acknowledged) {
          // A refresh started before the subscription can miss changes; always reconcile on ack.
          schedule(null);
        }
        acknowledged = frame.active;
      } else if (frame.type === "ticket_subscriptions_reset") {
        acknowledged = false;
        setBoardAck(null);
      } else if (frame.type === "board_ticket_changed" && frame.project_id === projectId) {
        if (frame.ticket_ids === null) schedule(null);
        else if (
          Array.isArray(frame.tickets) &&
          frame.tickets.length <= 50 &&
          frame.tickets.every(
            (ticket) =>
              ticket !== null &&
              typeof ticket.id === "string" &&
              (ticket.stage_id === null || typeof ticket.stage_id === "string"),
          )
        ) {
          schedule(frame.tickets);
        }
      }
    };
    const stopStatus = factoryUpdatesSocket.subscribeStatus(() => {
      if (!factoryUpdatesSocket.isConnected()) {
        acknowledged = false;
        setBoardAck(null);
      }
    });
    const stopSessions = statusEnabled
      ? sessionUpdatesSocket.subscribe((frame) => {
          if (document.visibilityState === "hidden") return;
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
            .map((ticket) => ({ id: ticket.id, stage_id: ticket.stage_id }));
          if (tickets.length) schedule(tickets, false);
        })
      : () => {};
    const stop = watchFactoryBoard(onFrame);
    return () => {
      disposed = true;
      clearTimeout(timer);
      stopSessions();
      stopStatus();
      stop();
    };
  }, [client, enabled, projectId, push, pushEnabled, visible, tabVisible, statusEnabled]);
  return {
    live: enabled && push && projectId !== null && boardAck === projectId,
    enabled: pushEnabled,
  };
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

/**
 * An owner's displayed board keeps its settings connection open, and re-reads the project's
 * settings when the server pushes a change made on this server. A write made on another server
 * is picked up by the board's timed re-read only while no Home space is linked;
 * otherwise it shows on the board's next settings read, such as a reopen or a reload.
 */
export function useOwnerSettingsPush(projectId: string, enabled: boolean): void {
  const client = useQueryClient();
  const info = useServerInfo();
  const capable = info !== "loading" && info.factory_project_settings_changes === true;
  const watching = enabled && capable;
  useEffect(() => {
    if (!watching) return;
    return watchProjectSettings((frame) => {
      // A snapshot is the acknowledgment of each (re)opened connection: re-read once, so a change
      // missed while a 1011 reconnect was in flight is picked up.
      const relevant =
        (frame.type === "settings_changed" && frame.project_id === projectId) ||
        frame.type === "snapshot";
      if (relevant) void client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    });
  }, [client, projectId, watching]);
}
