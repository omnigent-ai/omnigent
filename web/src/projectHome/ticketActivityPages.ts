import type { InfiniteData } from "@tanstack/react-query";
import type { EventPage } from "@/lib/projectTicketsApi";

/** Reads a refresh may spend catching up on new events before it reads the newest page again. */
const CATCH_UP_READS = 4;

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
export async function readActivityPage({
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
  const { events, last, complete } = await readNewer(after, readAfter, CATCH_UP_READS);
  if (complete && events.length === 0) return page;
  const data = [...page.data, ...events];
  // Reading backwards, a gap would open below the newest page. Reading forwards, the next
  // page starts after the newest event, and the reader loads the rest as they scroll down.
  if (!complete) return loadsOlder ? null : { ...page, data, has_more: true, last_position: last };
  return loadsOlder ? { ...page, data } : { ...page, data, last_position: last };
}

/** The events after *after*, in up to *reads* reads; `complete` once none are left. */
async function readNewer(
  after: number,
  readAfter: (position: number) => Promise<EventPage>,
  reads: number,
): Promise<{ events: EventPage["data"]; last: number; complete: boolean }> {
  if (reads === 0) return { events: [], last: after, complete: false };
  const newer = await readAfter(after);
  const fresh = newer.data.filter((event) => event.position > after);
  const last = fresh.at(-1)?.position ?? after;
  if (!newer.has_more || fresh.length === 0) return { events: fresh, last, complete: true };
  const rest = await readNewer(last, readAfter, reads - 1);
  return { ...rest, events: [...fresh, ...rest.events] };
}
