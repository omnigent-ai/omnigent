import { useMemo } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { factoryKeys, listTicketEvents } from "@/lib/factoryApi";

/** Pages stay in fetch order; consumers render the returned events in time order. */
export function useFactoryTicketActivity(projectId: string, ticketId: string) {
  const info = useServerInfo();
  const loadsOlder = info !== "loading" && info.factory_ticket_events_newest_first === true;
  const query = useInfiniteQuery({
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "events", loadsOlder],
    queryFn: ({ pageParam }) => listTicketEvents(projectId, ticketId, pageParam, loadsOlder),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: info !== "loading",
  });
  const pages = query.data?.pages;
  const events = useMemo(() => {
    const entries = pages?.flatMap((page) => page.data) ?? [];
    return loadsOlder ? entries.reverse() : entries;
  }, [pages, loadsOlder]);
  return { ...query, events, loadsOlder };
}
