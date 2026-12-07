import type { InfiniteData, QueryClient } from "@tanstack/react-query";
import { factoryKeys } from "@/lib/factoryApi";
import type { Page, TicketEvent } from "@/lib/factoryApi";

export type ActivityPage = Page<TicketEvent> & {
  incarnation?: string;
  pendingNewer?: { data: TicketEvent[]; after: string; boundary: number };
  fallbackAfter?: string | null;
};
export type ActivityData = InfiniteData<ActivityPage, string | null>;
const CATCH_UP_READS = 4;

/** Reset derived ticket queries while history keeps its own lifetime evidence. */
export function resetTicketActivityCache(client: QueryClient, projectId: string, ticketId: string) {
  const key = factoryKeys.ticket(projectId, ticketId);
  const reset = client.resetQueries({
    queryKey: key,
    predicate: (query) =>
      query.queryKey.length > key.length && query.queryKey[key.length] !== "events",
  });
  // Keep the panel mounted while refreshing its details, so its watch remains subscribed.
  void client.invalidateQueries({ queryKey: key, exact: true });
  return reset;
}

/** Keep the token inside history pages so both expire together. */
export function observeTicketIncarnation(
  client: QueryClient,
  projectId: string,
  ticketId: string,
  incarnation: string,
): boolean {
  const key = [...factoryKeys.ticket(projectId, ticketId), "events"];
  const histories = client.getQueriesData<ActivityData>({ queryKey: key });
  if (
    histories.some(([, data]) => data?.pages[0] !== undefined) &&
    histories.every(([, data]) => data === undefined || data.pages[0]?.incarnation === incarnation)
  )
    return false;
  void client.cancelQueries({ queryKey: key });
  for (const loadsOlder of [false, true]) {
    client.setQueryData<ActivityData>([...key, loadsOlder], {
      pages: [{ data: [], next_cursor: null, incarnation }],
      pageParams: [null],
    });
  }
  void resetTicketActivityCache(client, projectId, ticketId);
  void client.invalidateQueries({ queryKey: key });
  return true;
}

/** Reuse immutable history pages, and append only a bounded batch of newer events. */
export async function readActivityPage({
  cached,
  pageParam,
  loadsOlder,
  readPage,
  readAfter,
}: {
  cached: ActivityData | undefined;
  pageParam: string | null;
  loadsOlder: boolean;
  readPage: (after: string | null) => Promise<ActivityPage>;
  readAfter?: (position: number, after: string | null) => Promise<ActivityPage>;
}): Promise<ActivityPage> {
  const incarnation = cached?.pages[0]?.incarnation;
  const read = async (): Promise<ActivityPage> => {
    const index = cached?.pageParams.indexOf(pageParam) ?? -1;
    const page = index >= 0 ? cached?.pages[index] : undefined;
    if (page === undefined || cached === undefined) return readPage(pageParam);
    const newestEnd = loadsOlder
      ? index === 0
      : index === cached.pages.length - 1 && page.next_cursor === null;
    if (!newestEnd) return page;
    const position = page.data.reduce((newest, event) => Math.max(newest, event.position), -1);
    if (position < 0) return readPage(pageParam);
    if (readAfter === undefined) {
      return loadsOlder
        ? recoverBackward(page, position, readPage)
        : recoverForward(page, pageParam, readPage);
    }
    const fresh = await readNewer(position, null, readAfter, CATCH_UP_READS);
    if (fresh.length === 0) return page;
    const events = new Map(page.data.map((event) => [event.position, event]));
    for (const event of fresh) if (event.position > position) events.set(event.position, event);
    const data = [...events.values()].sort((left, right) =>
      loadsOlder ? right.position - left.position : left.position - right.position,
    );
    return { ...page, data };
  };
  const page = await read();
  return incarnation === undefined ? page : { ...page, incarnation };
}

async function readNewer(
  position: number,
  after: string | null,
  readAfter: (position: number, after: string | null) => Promise<ActivityPage>,
  remaining: number,
): Promise<TicketEvent[]> {
  const page = await readAfter(position, after);
  if (
    remaining === 1 ||
    page.next_cursor === null ||
    page.next_cursor === after ||
    page.data.length === 0
  )
    return page.data;
  const rest = await readNewer(position, page.next_cursor, readAfter, remaining - 1);
  return [...page.data, ...rest];
}

/** Older servers expose only opaque page cursors; bridge the newest gap over bounded ticks. */
async function recoverBackward(
  cached: ActivityPage,
  boundary: number,
  readPage: (after: string | null) => Promise<ActivityPage>,
): Promise<ActivityPage> {
  const pending = cached.pendingNewer?.boundary === boundary ? cached.pendingNewer : undefined;
  const read = async (
    after: string | null,
    data: TicketEvent[],
    remaining: number,
  ): Promise<ActivityPage> => {
    const page = await readPage(after);
    const accumulated = [...data, ...page.data.filter((event) => event.position > boundary)];
    const bridged =
      page.data.some((event) => event.position <= boundary) || page.next_cursor === null;
    if (bridged) {
      const merged = new Map(
        [...cached.data, ...accumulated].map((event) => [event.position, event]),
      );
      return {
        ...cached,
        data: [...merged.values()].sort((left, right) => right.position - left.position),
        pendingNewer: undefined,
      };
    }
    if (page.next_cursor === after) return { ...cached, pendingNewer: undefined };
    if (remaining === 1) {
      return { ...cached, pendingNewer: { data: accumulated, after: page.next_cursor!, boundary } };
    }
    return read(page.next_cursor, accumulated, remaining - 1);
  };
  return read(pending?.after ?? null, pending?.data ?? [], CATCH_UP_READS);
}

async function recoverForward(
  cached: ActivityPage,
  pageParam: string | null,
  readPage: (after: string | null) => Promise<ActivityPage>,
): Promise<ActivityPage> {
  const read = async (
    after: string | null,
    data: TicketEvent[],
    remaining: number,
  ): Promise<ActivityPage> => {
    const page = await readPage(after);
    const accumulated = [...data, ...page.data];
    if (page.next_cursor !== null && page.next_cursor !== after && remaining > 1)
      return read(page.next_cursor, accumulated, remaining - 1);
    const merged = new Map(
      [...cached.data, ...accumulated].map((event) => [event.position, event]),
    );
    return {
      ...cached,
      data: [...merged.values()].sort((left, right) => left.position - right.position),
      fallbackAfter: page.next_cursor ?? after,
    };
  };
  return read(cached.fallbackAfter ?? pageParam, [], CATCH_UP_READS);
}
