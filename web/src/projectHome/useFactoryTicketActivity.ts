import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import {
  useInfiniteQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
} from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isRetryableRequestError } from "@/lib/queryRetry";
import {
  factoryFilesUnsupported,
  factoryKeys,
  listTicketEvents,
  type Ticket,
  type TicketEvent,
  type Page,
} from "@/lib/factoryApi";
import { readActivityPage, type ActivityData } from "./ticketActivityPages";
import { useTicketActivityPush } from "./useTicketActivityPush";
import { ticketFinalResultKey } from "@/lib/factoryTicketResults";

function ticketEventsKey(projectId: string, ticketId: string, loadsOlder: boolean) {
  return [...factoryKeys.ticket(projectId, ticketId), "events", loadsOlder];
}

function windowKey(
  projectId: string,
  ticketId: string,
  loadsOlder: boolean,
  target: number | null,
) {
  return [...ticketEventsKey(projectId, ticketId, loadsOlder), "window", target];
}

interface WindowParam {
  initial?: boolean;
  newestFirst: boolean;
  after?: string;
  since?: number;
  before?: number;
}
type WindowPage = Page<TicketEvent> & { newestFirst: boolean; trusted: boolean };
type WindowData = InfiniteData<WindowPage, WindowParam>;
const JUMP_CONTEXT = 3;

function containsTarget(events: readonly TicketEvent[], target: number) {
  return (
    events.some((entry) => entry.position === target) ||
    (events.length > 0 && events[0].position <= target && events.at(-1)!.position >= target)
  );
}

function hasTarget(events: readonly TicketEvent[], target: number | null) {
  const entry = events.find((event) => event.position === target);
  return (
    entry !== undefined &&
    (entry.kind !== "ask" || events.some((event) => event.position === entry.position - 1))
  );
}

function cachedWindowKey(
  client: QueryClient,
  projectId: string,
  ticketId: string,
  loadsOlder: boolean,
  target: number | null,
) {
  const key = windowKey(projectId, ticketId, loadsOlder, target);
  if (client.getQueryState(key) || target === null) return key;
  return (
    client
      .getQueryCache()
      .findAll({ queryKey: ticketEventsKey(projectId, ticketId, loadsOlder) })
      .find((query) => {
        if (query.queryKey.at(-2) !== "window") return false;
        const data = query.state.data as WindowData | undefined;
        return (
          data?.pages.every((page) => page.trusted) &&
          hasTarget(
            data.pages.flatMap((page) => page.data),
            target,
          )
        );
      })?.queryKey ?? key
  );
}

/** The events the ticket's timeline has loaded, oldest first, read from its cache with no request. */
export function useLoadedTicketEvents(projectId: string, ticketId: string): readonly TicketEvent[] {
  const client = useQueryClient();
  const subscribe = useCallback(
    (onChange: () => void) => client.getQueryCache().subscribe(onChange),
    [client],
  );
  const readCachedPages = useMemo(() => {
    let previous: (ActivityData | WindowData)[] = [];
    return () => {
      const next = client
        .getQueryCache()
        .findAll({ queryKey: [...factoryKeys.ticket(projectId, ticketId), "events"] })
        .flatMap((query) => {
          const data = query.state.data as ActivityData | WindowData | undefined;
          return data ? [data] : [];
        });
      // Cache notifications also cover metadata changes; snapshots must retain their identity.
      if (next.length !== previous.length || next.some((data, index) => data !== previous[index]))
        previous = next;
      return previous;
    };
  }, [client, projectId, ticketId]);
  const cachedPages = useSyncExternalStore(subscribe, readCachedPages);
  return useMemo(() => {
    const merged = new Map<number, TicketEvent>();
    for (const data of cachedPages)
      for (const page of data.pages) {
        if ("trusted" in page && !page.trusted) continue;
        for (const event of page.data) merged.set(event.position, event);
      }
    return [...merged.values()].sort((left, right) => left.position - right.position);
  }, [cachedPages]);
}

/** Pages keep their history boundaries while the newest end gains committed events. */
export function useFactoryTicketActivity(
  projectId: string,
  ticketId: string,
  target: number | null = null,
) {
  const info = useServerInfo();
  const loadsOlder = info !== "loading" && info.factory_ticket_events_newest_first === true;
  const incremental = info !== "loading" && info.ticket_activity_push === true;
  const push = useTicketActivityPush(projectId, ticketId, incremental);
  const client = useQueryClient();
  const queryKey = ticketEventsKey(projectId, ticketId, loadsOlder);
  const cached = client.getQueryData<ActivityData>(queryKey);
  const cachedEntries = cached?.pages.flatMap((page) => page.data) ?? [];
  const needsWindow = target !== null && !hasTarget(cachedEntries, target);
  // Keep a middle window separate from the normally refreshed history and page only on request.
  const window = useInfiniteQuery({
    queryKey: cachedWindowKey(client, projectId, ticketId, loadsOlder, target),
    initialPageParam: (loadsOlder
      ? {
          initial: true,
          newestFirst: true,
          before: Math.min(2 ** 31 - 1, (target ?? 0) + JUMP_CONTEXT + 1),
        }
      : {
          initial: true,
          newestFirst: false,
          since: target !== null && target > JUMP_CONTEXT ? target - JUMP_CONTEXT - 1 : undefined,
        }) as WindowParam,
    queryFn: async ({ pageParam }): Promise<WindowPage> => {
      const page = await listTicketEvents(
        projectId,
        ticketId,
        pageParam.after ?? null,
        pageParam.newestFirst,
        pageParam.since,
        pageParam.before,
      );
      const data = pageParam.newestFirst ? [...page.data].reverse() : page.data;
      return {
        ...page,
        data,
        newestFirst: pageParam.newestFirst,
        trusted: pageParam.initial
          ? target !== null && containsTarget(data, target)
          : data.every(
              (event) =>
                (pageParam.before === undefined || event.position < pageParam.before) &&
                (pageParam.since === undefined || event.position > pageParam.since),
            ),
      };
    },
    getNextPageParam: (page, _pages, param): WindowParam | undefined => {
      if (!page.trusted || page.data.length === 0) return undefined;
      if (!page.newestFirst)
        return page.next_cursor && page.next_cursor !== param.after
          ? { newestFirst: false, after: page.next_cursor }
          : undefined;
      return { newestFirst: false, since: page.data.at(-1)!.position };
    },
    getPreviousPageParam: (page, _pages, param): WindowParam | undefined => {
      if (!page.trusted || page.data.length === 0 || page.data[0].position === 0) return undefined;
      if (page.newestFirst)
        return page.next_cursor && page.next_cursor !== param.after
          ? { newestFirst: true, after: page.next_cursor }
          : undefined;
      return { newestFirst: true, before: page.data[0].position };
    },
    enabled: info !== "loading" && !push.removed && needsWindow,
    staleTime: Infinity,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const windowActive = needsWindow && window.data?.pages.every((page) => page.trusted) !== false;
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
    getNextPageParam: (page, _pages, _param, params) =>
      page.data.length > 0 && !params.includes(page.next_cursor) ? page.next_cursor : null,
    enabled: info !== "loading" && !push.removed && !windowActive,
    refetchInterval: caughtUp || windowActive ? false : 5000,
    refetchOnWindowFocus: false,
    refetchOnMount: true,
  });
  const catchUpAttempt = useRef<string | null>(null);
  const { refetch, isFetching } = query;
  useEffect(() => {
    if (
      windowActive ||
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
    const attempt = JSON.stringify([projectId, ticketId, push.position, latest]);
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
    push.removed,
    latest,
    isFetching,
    refetch,
    windowActive,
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
  const seenNewest = useRef<{ ticketId: string; position: number } | null>(null);
  useEffect(() => {
    if (latest < 0 || push.removed) return;
    const previous = seenNewest.current?.ticketId === ticketId ? seenNewest.current : null;
    seenNewest.current = { ticketId, position: Math.max(latest, previous?.position ?? -1) };
    if (previous !== null && latestOutput > previous.position) {
      for (const listingKey of [
        factoryKeys.ticketPullRequests(projectId, ticketId),
        factoryKeys.ticketAttachments(projectId, ticketId),
      ]) {
        if (factoryFilesUnsupported(client.getQueryState(listingKey)?.error)) continue;
        void client.invalidateQueries({ queryKey: listingKey, exact: true });
      }
    }
  }, [latest, latestOutput, client, projectId, ticketId, push.removed]);
  const pages = query.data?.pages;
  const windowPages = window.data?.pages;
  const events = useMemo(() => {
    if (push.removed) return [];
    if (windowActive) return windowPages?.flatMap((page) => page.data) ?? [];
    const entries = pages?.flatMap((page) => page.data) ?? [];
    return loadsOlder ? entries.reverse() : entries;
  }, [pages, loadsOlder, push.removed, windowActive, windowPages]);
  const windowDirection = (older: boolean) => ({
    hasNextPage: older ? window.hasPreviousPage : window.hasNextPage,
    fetchNextPage: older ? window.fetchPreviousPage : window.fetchNextPage,
    isFetchingNextPage: older ? window.isFetchingPreviousPage : window.isFetchingNextPage,
    isFetchNextPageError: older ? window.isFetchPreviousPageError : window.isFetchNextPageError,
  });
  return {
    ...(windowActive ? { ...window, ...windowDirection(loadsOlder) } : query),
    events,
    loadsOlder,
    windowActive,
    oppositePage: windowActive
      ? { ...window, ...windowDirection(!loadsOlder), loadsOlder: !loadsOlder }
      : null,
  };
}
