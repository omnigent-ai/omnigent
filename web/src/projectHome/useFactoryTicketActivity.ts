import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import {
  infiniteQueryOptions,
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
  TICKET_EVENTS_PAGE_SIZE,
  type Ticket,
  type TicketEvent,
} from "@/lib/factoryApi";
import { readActivityPage, type ActivityData, type ActivityPage } from "./ticketActivityPages";
import { useTicketActivityPush } from "./useTicketActivityPush";
import { ticketFinalResultKey } from "@/lib/factoryTicketResults";
import { ticketSectionMountOptions } from "./ticketSectionMountOptions";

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
type WindowPage = ActivityPage & {
  newestFirst: boolean;
  trusted: boolean;
  atNewest: boolean;
  newerCursor?: string | null;
  sinceSupported?: boolean;
  legacyRefresh?: boolean;
};
type WindowData = InfiniteData<WindowPage, WindowParam>;
const JUMP_CONTEXT = 3;
const ACTIVITY_REFRESH_INTERVAL_MS = 5000;

function hasExhaustedNewerEdge(page: WindowPage | undefined) {
  return (
    page?.trusted === true &&
    page.atNewest &&
    !page.newerCursor &&
    (page.newestFirst || page.next_cursor === null)
  );
}

function windowPageIndex(cached: WindowData | undefined, param: WindowParam) {
  const key = JSON.stringify(param);
  return cached?.pageParams.findIndex((candidate) => JSON.stringify(candidate) === key) ?? -1;
}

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
  const exact = client.getQueryData<WindowData>(key);
  if (exact?.pages.every((page) => page.trusted) || target === null) return key;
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

export function getTrustedTicketActivityEvents(
  data: Pick<ActivityData, "pages"> | undefined,
): TicketEvent[] {
  return data?.pages.flatMap((page) => ("trusted" in page && !page.trusted ? [] : page.data)) ?? [];
}

/** The events the ticket's timeline has loaded, oldest first, read from its cache with no request. */
export function useLoadedTicketEvents(projectId: string, ticketId: string): readonly TicketEvent[] {
  const client = useQueryClient();
  const eventsPrefix = useMemo(
    () => [...factoryKeys.ticket(projectId, ticketId), "events"],
    [projectId, ticketId],
  );
  const subscribe = useCallback(
    (onChange: () => void) =>
      client.getQueryCache().subscribe((event) => {
        if (event.type.startsWith("observer")) return;
        if (event.type === "added" && event.query.state.data === undefined) return;
        if (eventsPrefix.every((part, index) => event.query.queryKey[index] === part)) onChange();
      }),
    [client, eventsPrefix],
  );
  const readCachedPages = useMemo(() => {
    let previous: (ActivityData | WindowData)[] = [];
    return () => {
      const next = client
        .getQueryCache()
        .findAll({ queryKey: eventsPrefix })
        .flatMap((query) => {
          const data = query.state.data as ActivityData | WindowData | undefined;
          return data ? [data] : [];
        });
      // Cache notifications also cover metadata changes; snapshots must retain their identity.
      if (next.length !== previous.length || next.some((data, index) => data !== previous[index]))
        previous = next;
      return previous;
    };
  }, [client, eventsPrefix]);
  const cachedPages = useSyncExternalStore(subscribe, readCachedPages);
  return useMemo(() => {
    const merged = new Map<number, TicketEvent>();
    for (const data of cachedPages)
      for (const event of getTrustedTicketActivityEvents(data)) merged.set(event.position, event);
    return [...merged.values()].sort((left, right) => left.position - right.position);
  }, [cachedPages]);
}

export function factoryTicketActivityOptions(
  client: QueryClient,
  projectId: string,
  ticketId: string,
  loadsOlder: boolean,
  incremental: boolean,
) {
  const queryKey = ticketEventsKey(projectId, ticketId, loadsOlder);
  return infiniteQueryOptions({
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
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
}

/** Pages keep their history boundaries while the newest end gains committed events. */
export function useFactoryTicketActivity(
  projectId: string,
  ticketId: string,
  target: number | null = null,
  lastPosition?: number,
  openedAt?: number,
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
  const windowQueryKey = cachedWindowKey(client, projectId, ticketId, loadsOlder, target);
  const windowQueryScope = JSON.stringify(windowQueryKey);
  // Keep the historical anchor separate; only an exhausted newer edge catches up live.
  const window = useInfiniteQuery({
    queryKey: windowQueryKey,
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
      const cachedWindow = client.getQueryData<WindowData>(windowQueryKey);
      const index = windowPageIndex(cachedWindow, pageParam);
      const cachedPage = index >= 0 ? cachedWindow?.pages[index] : undefined;
      if (cachedPage && cachedWindow) {
        if (!cachedPage.trusted || index !== cachedWindow.pages.length - 1 || !cachedPage.atNewest)
          return cachedPage;
        const boundary = cachedWindow.pages.reduce(
          (highest, page) =>
            page.data.reduce((position, event) => Math.max(position, event.position), highest),
          -1,
        );
        const recoverLegacy = async (): Promise<WindowPage> => {
          const after = loadsOlder ? null : (pageParam.after ?? null);
          const recovered = await readActivityPage({
            cached: {
              pages: [
                {
                  ...cachedPage,
                  data: loadsOlder ? [...cachedPage.data].reverse() : cachedPage.data,
                  next_cursor: null,
                },
              ],
              pageParams: [after],
            },
            pageParam: after,
            loadsOlder,
            readPage: (cursor) => listTicketEvents(projectId, ticketId, cursor, loadsOlder),
          });
          const existing = new Set(cachedPage.data.map((event) => event.position));
          return {
            ...cachedPage,
            ...recovered,
            data: recovered.data
              .filter((event) => event.position > boundary || existing.has(event.position))
              .sort((left, right) => left.position - right.position),
            next_cursor: cachedPage.next_cursor,
            newerCursor: cachedPage.newerCursor,
            legacyRefresh: true,
          };
        };
        if (
          cachedPage.legacyRefresh ||
          (!incremental && !cachedWindow.pages.some((page) => page.sinceSupported))
        )
          return recoverLegacy();
        const merged = new Map(cachedPage.data.map((event) => [event.position, event]));
        const readNewer = async (after: string | null, remaining: number): Promise<WindowPage> => {
          const fresh = await listTicketEvents(projectId, ticketId, after, false, boundary);
          if (
            fresh.data.some((event) => event.position <= boundary) ||
            (fresh.data.length === 0 && fresh.next_cursor !== null) ||
            (fresh.next_cursor !== null && fresh.next_cursor === after)
          )
            return recoverLegacy();
          for (const event of fresh.data)
            if (event.position > boundary) merged.set(event.position, event);
          if (fresh.next_cursor !== null && remaining > 1)
            return readNewer(fresh.next_cursor, remaining - 1);
          return {
            ...cachedPage,
            data: [...merged.values()].sort((left, right) => left.position - right.position),
            ...(cachedPage.newestFirst
              ? { newerCursor: fresh.next_cursor }
              : { next_cursor: fresh.next_cursor }),
            atNewest: fresh.next_cursor === null,
          };
        };
        return readNewer(null, 4);
      }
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
        sinceSupported:
          pageParam.since !== undefined &&
          page.data.length > 0 &&
          page.data.every((event) => event.position > pageParam.since!),
        atNewest: pageParam.newestFirst
          ? (lastPosition !== undefined && (data.at(-1)?.position ?? -1) >= lastPosition) ||
            (push.position !== null && (data.at(-1)?.position ?? -1) >= push.position)
          : pageParam.before === undefined && page.next_cursor === null,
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
      const cachedWindow = client.getQueryData<WindowData>(windowQueryKey);
      const index = windowPageIndex(cachedWindow, param);
      if (index >= 0 && cachedWindow && index < cachedWindow.pages.length - 1)
        return cachedWindow.pageParams[index + 1];
      if (!page.trusted || page.data.length === 0) return undefined;
      if (page.newerCursor !== undefined)
        return page.newerCursor ? { newestFirst: false, after: page.newerCursor } : undefined;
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
      const before = page.data[0].position;
      return loadsOlder
        ? { newestFirst: true, before }
        : {
            newestFirst: false,
            before,
            since:
              before > TICKET_EVENTS_PAGE_SIZE ? before - TICKET_EVENTS_PAGE_SIZE - 1 : undefined,
          };
    },
    enabled: info !== "loading" && !push.removed && needsWindow,
    staleTime: Infinity,
    refetchInterval: (query) => {
      const pages = query.state.data?.pages;
      const newest =
        pages?.reduce(
          (highest, page) =>
            page.data.reduce((position, event) => Math.max(position, event.position), highest),
          -1,
        ) ?? -1;
      const caughtUp = push.live && push.position !== null && newest >= push.position;
      return needsWindow &&
        !push.removed &&
        pages?.every((page) => page.trusted) &&
        hasExhaustedNewerEdge(pages.at(-1)) &&
        !caughtUp
        ? ACTIVITY_REFRESH_INTERVAL_MS
        : false;
    },
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const windowActive = needsWindow && window.data?.pages.every((page) => page.trusted) !== false;
  const activePages = windowActive ? window.data?.pages : cached?.pages;
  const newestWindowPage = window.data?.pages.at(-1);
  const windowNewerEdgeExhausted = hasExhaustedNewerEdge(newestWindowPage);
  const latest =
    activePages?.reduce(
      (position, page) =>
        page.data.reduce((last, event) => Math.max(last, event.position), position),
      -1,
    ) ?? -1;
  const caughtUp = push.live && push.position !== null && latest >= push.position;
  const query = useInfiniteQuery({
    ...factoryTicketActivityOptions(client, projectId, ticketId, loadsOlder, incremental),
    enabled: info !== "loading" && !push.removed && !windowActive,
    refetchInterval: caughtUp || windowActive ? false : ACTIVITY_REFRESH_INTERVAL_MS,
    refetchOnWindowFocus: false,
    refetchOnMount: true,
    ...ticketSectionMountOptions(openedAt),
  });
  const catchUpAttempt = useRef<string | null>(null);
  const { refetch, isFetching } = windowActive ? window : query;
  useEffect(() => {
    if (
      (windowActive && !windowNewerEdgeExhausted) ||
      !incremental ||
      !push.live ||
      push.position === null ||
      push.removed ||
      push.position <= latest
    ) {
      if (!windowActive) catchUpAttempt.current = null;
      return;
    }
    if (isFetching) return;
    const attempt = JSON.stringify([
      projectId,
      ticketId,
      windowActive ? windowQueryScope : null,
      push.position,
      windowActive ? null : latest,
    ]);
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
    windowNewerEdgeExhausted,
    windowQueryScope,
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
    activePages?.reduce(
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
  const eventScope = JSON.stringify([projectId, ticketId]);
  const previousVisible = useRef<{ scope: string; events: TicketEvent[] } | null>(null);
  const events = useMemo(() => {
    if (push.removed) return [];
    if (windowActive && !windowPages)
      return previousVisible.current?.scope === eventScope ? previousVisible.current.events : [];
    if (windowActive) return windowPages?.flatMap((page) => page.data) ?? [];
    const entries = pages?.flatMap((page) => page.data) ?? [];
    return loadsOlder ? entries.reverse() : entries;
  }, [pages, loadsOlder, push.removed, windowActive, windowPages, eventScope]);
  useEffect(() => {
    if (push.removed || previousVisible.current?.scope !== eventScope)
      previousVisible.current = null;
    if (!push.removed && (windowActive ? window.data : query.data))
      previousVisible.current = { scope: eventScope, events };
  }, [push.removed, eventScope, windowActive, window.data, query.data, events]);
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
    isLoadError: windowActive
      ? window.isLoadingError || window.isRefetchError
      : query.isLoadingError || query.isRefetchError,
    oppositePage: windowActive
      ? { ...window, ...windowDirection(!loadsOlder), loadsOlder: !loadsOlder }
      : null,
  };
}
