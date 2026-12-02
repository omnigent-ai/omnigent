import { useInfiniteQuery } from "@tanstack/react-query";
import { factoryKeys, listTicketRequests } from "@/lib/factoryApi";

/**
 * The caller's Factory Inbox, exactly as the server lists it: open asks routed to
 * them and comments that cc'd them. Nothing is requested while `enabled` is off.
 */
export function useTicketRequests(enabled: boolean) {
  const query = useInfiniteQuery({
    queryKey: factoryKeys.requests,
    queryFn: ({ pageParam }) => listTicketRequests(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled,
  });
  const pages = enabled ? (query.data?.pages ?? []) : [];
  return {
    query,
    items: pages.flatMap((page) => page.data),
    /** Some board had more open asks than the Inbox keeps. */
    asksMore: pages.some((page) => page.asks_more),
  };
}
