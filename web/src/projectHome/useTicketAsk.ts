import { useEffect, useRef, type RefObject } from "react";
import { activityCovers, type TicketEvent } from "@/lib/projectTicketsApi";

/**
 * Scroll a ticket's activity to the question it was opened for (the Inbox's
 * `ask` link), loading older pages until it's there, and report its position so
 * the item can be highlighted. Returns `null` without a target or until it loads.
 * `loadsOlder` says whether the next page holds older events or newer ones.
 */
export function useTicketAsk({
  askPosition,
  events,
  hasNextPage,
  isFetching,
  fetchNextPage,
  containerRef,
  loadsOlder = true,
}: {
  askPosition: number | null;
  events: TicketEvent[];
  hasNextPage: boolean;
  isFetching: boolean;
  fetchNextPage: () => unknown;
  containerRef: RefObject<HTMLElement | null>;
  loadsOlder?: boolean;
}): number | null {
  const scrolled = useRef(false);
  const reached =
    askPosition !== null && activityCovers(events, !hasNextPage, askPosition, loadsOlder);
  const target =
    askPosition === null || !reached
      ? null
      : (events.find((event) => event.position >= askPosition)?.position ?? null);

  useEffect(() => {
    if (askPosition !== null && !reached && hasNextPage && !isFetching) {
      void fetchNextPage();
    }
  }, [askPosition, reached, hasNextPage, isFetching, fetchNextPage]);

  useEffect(() => {
    if (scrolled.current || target === null) return;
    const item = containerRef.current?.querySelector(`[data-ticket-event-position="${target}"]`);
    if (!item) return;
    scrolled.current = true;
    // A direct jump, so an earlier page loading on the way can't leave it short.
    item.scrollIntoView({ block: "center" });
  }, [target, containerRef]);

  return target;
}

/** Parse the `ask` query value: a non-negative activity position, else `null`. */
export function parseAskPosition(value: string | null): number | null {
  if (value === null || !/^\d+$/.test(value)) return null;
  return Number(value);
}
