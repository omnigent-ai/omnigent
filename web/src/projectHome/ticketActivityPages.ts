import type { InfiniteData } from "@tanstack/react-query";
import type { Page, TicketEvent } from "@/lib/factoryApi";

export type ActivityPage = Page<TicketEvent>;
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
  readPage: () => Promise<ActivityPage>;
  readAfter: (position: number, after: string | null) => Promise<ActivityPage>;
}): Promise<ActivityPage> {
  const index = cached?.pageParams.indexOf(pageParam) ?? -1;
  const page = index >= 0 ? cached?.pages[index] : undefined;
  if (page === undefined || cached === undefined) return readPage();
  const newestEnd = loadsOlder
    ? index === 0
    : index === cached.pages.length - 1 && page.next_cursor === null;
  if (!newestEnd) return page;
  const position = Math.max(-1, ...page.data.map((event) => event.position));
  if (position < 0) return readPage();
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
