import { useEffect, useMemo, useRef } from "react";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  factoryFilesUnsupported,
  factoryKeys,
  listTicketEvents,
  type Ticket,
} from "@/lib/factoryApi";
import { readActivityPage, type ActivityData } from "./ticketActivityPages";
import { useTicketActivityPush } from "./useTicketActivityPush";
import { ticketFinalResultKey } from "@/lib/factoryTicketResults";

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
      readActivityPage({
        cached: client.getQueryData<ActivityData>(queryKey),
        pageParam,
        loadsOlder,
        readPage: (after) => listTicketEvents(projectId, ticketId, after, loadsOlder),
        readAfter: incremental
          ? (position, after) => listTicketEvents(projectId, ticketId, after, false, position)
          : undefined,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: info !== "loading" && !push.removed,
    refetchInterval: caughtUp ? false : 5000,
    refetchOnWindowFocus: false,
    refetchOnMount: true,
  });
  const catchUpAttempt = useRef<string | null>(null);
  const { refetch, isFetching } = query;
  useEffect(() => {
    if (
      !incremental ||
      !push.live ||
      push.position === null ||
      push.removed ||
      push.position <= latest
    ) {
      catchUpAttempt.current = null;
      return;
    }
    if (isFetching) return;
    const attempt = JSON.stringify([projectId, ticketId, push.incarnation, push.position, latest]);
    if (catchUpAttempt.current === attempt) return;
    const timer = setTimeout(() => {
      catchUpAttempt.current = attempt;
      void refetch({ cancelRefetch: false });
    }, 75);
    return () => clearTimeout(timer);
  }, [
    incremental,
    projectId,
    ticketId,
    push.live,
    push.position,
    push.incarnation,
    push.removed,
    latest,
    isFetching,
    refetch,
  ]);
  useEffect(() => {
    if (latest < 0 || push.removed) return;
    const ticket = client.getQueryData<Ticket>(factoryKeys.ticket(projectId, ticketId));
    if (ticket !== undefined && latest > ticket.last_position) {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticketId),
        exact: true,
      });
      void client.invalidateQueries({ queryKey: ticketFinalResultKey(projectId, ticketId) });
    }
  }, [latest, client, projectId, ticketId, push.removed]);
  // New outputs refresh file and pull-request listings; older pages are already listed.
  const latestOutput =
    cached?.pages.reduce(
      (position, page) =>
        page.data.reduce(
          (last, event) => (event.kind === "output" ? Math.max(last, event.position) : last),
          position,
        ),
      -1,
    ) ?? -1;
  const seenNewest = useRef<{
    ticketId: string;
    incarnation: string | null;
    position: number;
  } | null>(null);
  useEffect(() => {
    if (latest < 0 || push.removed) return;
    const previous =
      seenNewest.current?.ticketId === ticketId &&
      seenNewest.current.incarnation === push.incarnation
        ? seenNewest.current
        : null;
    seenNewest.current = {
      ticketId,
      incarnation: push.incarnation,
      position: Math.max(latest, previous?.position ?? -1),
    };
    if (previous !== null && latestOutput > previous.position) {
      for (const listingKey of [
        factoryKeys.ticketPullRequests(projectId, ticketId),
        factoryKeys.ticketAttachments(projectId, ticketId),
      ]) {
        if (factoryFilesUnsupported(client.getQueryState(listingKey)?.error)) continue;
        void client.invalidateQueries({ queryKey: listingKey, exact: true });
      }
    }
  }, [latest, latestOutput, client, projectId, ticketId, push.removed, push.incarnation]);
  const pages = query.data?.pages;
  const events = useMemo(() => {
    if (push.removed) return [];
    const entries = pages?.flatMap((page) => page.data) ?? [];
    return loadsOlder ? entries.reverse() : entries;
  }, [pages, loadsOlder, push.removed]);
  return {
    ...query,
    events,
    loadsOlder,
    incarnation:
      push.incarnation ??
      client.getQueryData<string>([...factoryKeys.ticket(projectId, ticketId), "incarnation"]),
  };
}
