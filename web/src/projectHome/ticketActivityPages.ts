import type { InfiniteData } from "@tanstack/react-query";
import type { Page, TicketEvent } from "@/lib/factoryApi";
import type { EventPage } from "@/lib/projectTicketsApi";

export type ActivityPage = Page<TicketEvent> & {
  pendingNewer?: { data: TicketEvent[]; after: string; boundary: number };
  fallbackAfter?: string | null;
};
export type ActivityData = InfiniteData<ActivityPage, string | null>;
const CATCH_UP_READS = 4;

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

/** Reads a refresh may spend catching up on new events before it reads the newest page again. */
const PROJECT_CATCH_UP_READS = 4;

/**
 * One page of a ticket's activity for its infinite query, read so that a refresh costs one
 * small request however many pages are loaded. Events don't change once written, so a page
 * already in the cache comes back as it is, except the page at the newest end, which gains
 * the events written after it. A page the cache doesn't have is read in full.
 *
 * @param cached The query's pages before this read, if any.
 * @param readPage Reads the page for *pageParam* in full.
 * @param readAfter Reads the events after *position*, oldest first.
 */
export async function readProjectActivityPage({
  cached,
  pageParam,
  loadsOlder,
  readPage,
  readAfter,
}: {
  cached: InfiniteData<EventPage, number> | undefined;
  pageParam: number;
  /** Pages run from the newest back, so the newest end is the first page. */
  loadsOlder: boolean;
  readPage: (pageParam: number) => Promise<EventPage>;
  readAfter: (position: number) => Promise<EventPage>;
}): Promise<EventPage> {
  const index = cached ? cached.pageParams.indexOf(pageParam) : -1;
  const page = index >= 0 ? cached?.pages[index] : undefined;
  if (!cached || !page) return readPage(pageParam);
  // Reading forwards, the newest end only exists once the last page reached it.
  const newestEnd = loadsOlder ? index === 0 : index === cached.pages.length - 1 && !page.has_more;
  if (!newestEnd) return page;
  return (await withNewerEvents(page, loadsOlder, readAfter)) ?? readPage(pageParam);
}

/**
 * *page* with the events written after its newest one, or null when there are too many to
 * catch up on and the newest page should be read again instead.
 */
async function withNewerEvents(
  page: EventPage,
  loadsOlder: boolean,
  readAfter: (position: number) => Promise<EventPage>,
): Promise<EventPage | null> {
  const after = page.data.at(-1)?.position ?? page.last_position;
  const { events, last, complete } = await readProjectNewer(
    after,
    readAfter,
    PROJECT_CATCH_UP_READS,
  );
  if (complete && events.length === 0) return page;
  const data = [...page.data, ...events];
  // Reading backwards, a gap would open below the newest page. Reading forwards, the next
  // page starts after the newest event, and the reader loads the rest as they scroll down.
  if (!complete) return loadsOlder ? null : { ...page, data, has_more: true, last_position: last };
  return loadsOlder ? { ...page, data } : { ...page, data, last_position: last };
}

/** The events after *after*, in up to *reads* reads; `complete` once none are left. */
async function readProjectNewer(
  after: number,
  readAfter: (position: number) => Promise<EventPage>,
  reads: number,
): Promise<{ events: EventPage["data"]; last: number; complete: boolean }> {
  if (reads === 0) return { events: [], last: after, complete: false };
  const newer = await readAfter(after);
  const fresh = newer.data.filter((event) => event.position > after);
  const last = fresh.at(-1)?.position ?? after;
  if (!newer.has_more || fresh.length === 0) return { events: fresh, last, complete: true };
  const rest = await readProjectNewer(last, readAfter, reads - 1);
  return { ...rest, events: [...fresh, ...rest.events] };
}
