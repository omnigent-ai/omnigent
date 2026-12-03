import { useEffect, useMemo, useRef } from "react";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { factoryKeys, listTicketEvents, type Ticket } from "@/lib/factoryApi";
import { readActivityPage, type ActivityData } from "./ticketActivityPages";
import { useTicketActivityPush } from "./useTicketActivityPush";

/** Pages keep their history boundaries while the newest end gains committed events. */
export function useFactoryTicketActivity(projectId: string, ticketId: string) {
  const info = useServerInfo();
  const loadsOlder = info !== "loading" && info.factory_ticket_events_newest_first === true;
  const incremental = info !== "loading" && info.ticket_activity_push === true;
  const push = useTicketActivityPush(projectId, ticketId, incremental);
  const client = useQueryClient();
  const queryKey = [...factoryKeys.ticket(projectId, ticketId), "events", loadsOlder];
  const cached = client.getQueryData<ActivityData>(queryKey);
  const latest =
    cached?.pages.reduce(
      (position, page) =>
        page.data.reduce((last, event) => Math.max(last, event.position), position),
      -1,
    ) ?? -1;
  const caughtUp = push.live && push.position !== null && latest >= push.position;
  const query = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) =>
      incremental
        ? readActivityPage({
            cached: client.getQueryData<ActivityData>(queryKey),
            pageParam,
            loadsOlder,
            readPage: () => listTicketEvents(projectId, ticketId, pageParam, loadsOlder),
            readAfter: (position, after) =>
              listTicketEvents(projectId, ticketId, after, false, position),
          })
        : listTicketEvents(projectId, ticketId, pageParam, loadsOlder),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: info !== "loading" && !push.removed,
    refetchInterval: caughtUp ? false : 5000,
    refetchOnWindowFocus: false,
    refetchOnMount: false,
  });
  const newest = useRef(latest);
  newest.current = latest;
  const { refetch } = query;
  useEffect(() => {
    if (push.position === null || push.removed || push.position <= newest.current) return;
    const timer = setTimeout(() => {
      void refetch({ cancelRefetch: false });
    }, 75);
    return () => clearTimeout(timer);
  }, [push.position, push.removed, refetch]);
  useEffect(() => {
    if (latest < 0 || push.removed) return;
    const ticket = client.getQueryData<Ticket>(factoryKeys.ticket(projectId, ticketId));
    if (ticket !== undefined && latest > ticket.last_position) {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticketId),
        exact: true,
      });
    }
  }, [latest, client, projectId, ticketId, push.removed]);
  const pages = query.data?.pages;
  const events = useMemo(() => {
    if (push.removed) return [];
    const entries = pages?.flatMap((page) => page.data) ?? [];
    return loadsOlder ? entries.reverse() : entries;
  }, [pages, loadsOlder, push.removed]);
  return { ...query, events, loadsOlder, removed: push.removed };
}
