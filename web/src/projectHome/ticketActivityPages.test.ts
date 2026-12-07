import { describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { factoryKeys } from "@/lib/factoryApi";
import type { TicketEvent } from "@/lib/factoryApi";
import {
  readActivityPage,
  observeTicketIncarnation,
  type ActivityData,
} from "./ticketActivityPages";

function event(position: number): TicketEvent {
  return {
    id: `event-${position}`,
    position,
    kind: "comment",
    user_id: null,
    session_id: null,
    payload: {},
    created_at: 1,
  };
}

function cache(): ActivityData {
  return {
    pages: [
      { data: [event(5), event(4)], next_cursor: "older" },
      { data: [event(3), event(2)], next_cursor: "oldest" },
      { data: [event(1), event(0)], next_cursor: null },
    ],
    pageParams: [null, "older", "oldest"],
  };
}

describe("incremental ticket activity", () => {
  it("retains all older pages and appends deduplicated new events at the newest end", async () => {
    const cached = cache();
    const readPage = vi.fn();
    const readAfter = vi
      .fn()
      .mockResolvedValue({ data: [event(5), event(6), event(7), event(6)], next_cursor: null });
    const newest = await readActivityPage({
      cached,
      pageParam: null,
      loadsOlder: true,
      readPage,
      readAfter,
    });
    expect(newest.data.map((item) => item.position)).toEqual([7, 6, 5, 4]);
    expect(newest.next_cursor).toBe("older");
    expect(readAfter).toHaveBeenCalledWith(5, null);
    const older = await readActivityPage({
      cached,
      pageParam: "older",
      loadsOlder: true,
      readPage,
      readAfter,
    });
    expect(older).toBe(cached.pages[1]);
    expect(readPage).not.toHaveBeenCalled();
    expect(readAfter).toHaveBeenCalledTimes(1);
  });

  it("limits each catch-up batch to four reads without skipping a large backlog", async () => {
    const cached = cache();
    const original = structuredClone(cached);
    let fail = true;
    const readAfter = vi.fn(async (_position: number, after: string | null) => {
      if (after !== null && fail) {
        fail = false;
        throw new Error("Temporary read failure");
      }
      const position = after === null ? 6 : Number(after) + 1;
      return { data: [event(position)], next_cursor: String(position) };
    });
    await expect(
      readActivityPage({ cached, pageParam: null, loadsOlder: true, readPage: vi.fn(), readAfter }),
    ).rejects.toThrow("Temporary read failure");
    expect(readAfter).toHaveBeenCalledTimes(2);
    expect(cached).toEqual(original);
    readAfter.mockClear();
    const updated = await readActivityPage({
      cached,
      pageParam: null,
      loadsOlder: true,
      readPage: vi.fn(),
      readAfter,
    });
    expect(readAfter).toHaveBeenCalledTimes(4);
    expect(updated.data.map((item) => item.position)).toEqual([9, 8, 7, 6, 5, 4]);
    const next = vi.fn().mockResolvedValue({ data: [event(10)], next_cursor: null });
    const complete = await readActivityPage({
      cached: { ...cached, pages: [updated, ...cached.pages.slice(1)] },
      pageParam: null,
      loadsOlder: true,
      readPage: vi.fn(),
      readAfter: next,
    });
    expect(next).toHaveBeenCalledWith(9, null);
    expect(complete.data.map((item) => item.position)).toEqual([10, 9, 8, 7, 6, 5, 4]);
  });

  it("keeps the cached page when a duplicate notification finds no new events", async () => {
    const cached = cache();
    const page = await readActivityPage({
      cached,
      pageParam: null,
      loadsOlder: true,
      readPage: vi.fn(),
      readAfter: vi.fn().mockResolvedValue({ data: [], next_cursor: null }),
    });
    expect(page).toBe(cached.pages[0]);
  });
  it("bounds older-server polling to the newest end while retaining older loaded pages", async () => {
    const cached = cache();
    const readPage = vi
      .fn()
      .mockResolvedValue({ data: [event(6), event(5)], next_cursor: "overlap" });
    const page = await readActivityPage({ cached, pageParam: null, loadsOlder: true, readPage });
    expect(page.data.map((item) => item.position)).toEqual([6, 5, 4]);
    expect(page.next_cursor).toBe("older");
    expect(await readActivityPage({ cached, pageParam: "older", loadsOlder: true, readPage })).toBe(
      cached.pages[1],
    );
    expect(readPage).toHaveBeenCalledTimes(1);
  });

  it("stages a large older-server gap across bounded ticks before displaying new history", async () => {
    const cached = cache();
    const readPage = vi.fn(async (after: string | null) => {
      const position = after === null ? 10 : Number(after);
      return { data: [event(position)], next_cursor: String(position - 1) };
    });
    const pending = await readActivityPage({ cached, pageParam: null, loadsOlder: true, readPage });
    expect(readPage).toHaveBeenCalledTimes(4);
    expect(pending.data).toBe(cached.pages[0].data);
    expect(pending.pendingNewer?.after).toBe("6");
    const complete = await readActivityPage({
      cached: { ...cached, pages: [pending, ...cached.pages.slice(1)] },
      pageParam: null,
      loadsOlder: true,
      readPage,
    });
    expect(readPage).toHaveBeenCalledTimes(6);
    expect(complete.data.map((item) => item.position)).toEqual([10, 9, 8, 7, 6, 5, 4]);
    expect(complete.next_cursor).toBe("older");
    expect(complete.pendingNewer).toBeUndefined();
  });

  it("resumes legacy forward fallback at the last bounded batch", async () => {
    const cached: ActivityData = {
      pages: [{ data: [event(0)], next_cursor: null }],
      pageParams: [null],
    };
    const readPage = vi.fn(async (after: string | null) => {
      const position = after === null ? 0 : Number(after);
      return { data: [event(position)], next_cursor: String(position + 1) };
    });
    const partial = await readActivityPage({
      cached,
      pageParam: null,
      loadsOlder: false,
      readPage,
    });
    expect(partial.data.map((item) => item.position)).toEqual([0, 1, 2, 3]);
    expect(partial.fallbackAfter).toBe("4");
    const nextRead = vi.fn().mockResolvedValue({ data: [event(4)], next_cursor: null });
    const complete = await readActivityPage({
      cached: { ...cached, pages: [partial] },
      pageParam: null,
      loadsOlder: false,
      readPage: nextRead,
    });
    expect(nextRead).toHaveBeenCalledWith("4");
    expect(complete.data.map((item) => item.position)).toEqual([0, 1, 2, 3, 4]);
  });
  it("restarts a repeating reverse cursor without exposing an unbridged gap", async () => {
    const cached = cache();
    const readPage = vi
      .fn()
      .mockResolvedValueOnce({ data: [event(10)], next_cursor: "stuck" })
      .mockResolvedValueOnce({ data: [event(9)], next_cursor: "stuck" })
      .mockResolvedValue({ data: [10, 9, 8, 7, 6, 5].map(event), next_cursor: "older" });
    const stalled = await readActivityPage({ cached, pageParam: null, loadsOlder: true, readPage });
    expect(stalled.data).toBe(cached.pages[0].data);
    expect(stalled.pendingNewer).toBeUndefined();
    const complete = await readActivityPage({
      cached: { ...cached, pages: [stalled, ...cached.pages.slice(1)] },
      pageParam: null,
      loadsOlder: true,
      readPage,
    });
    expect(readPage).toHaveBeenLastCalledWith(null);
    expect(complete.data.map((item) => item.position)).toEqual([10, 9, 8, 7, 6, 5, 4]);
  });
});

// A lifetime change must discard every old page, even when a forward read has no newer rows.
it.each([0, 5])("replaces cached history after a replacement at position %s", async (position) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = [...factoryKeys.ticket("project", "ticket"), "events", true];
  client.setQueryData(factoryKeys.ticket("project", "ticket"), { title: "Original" });
  observeTicketIncarnation(client, "project", "ticket", "original");
  const original = {
    ...cache(),
    pages: cache().pages.map((page) => ({ ...page, incarnation: "original" })),
  };
  client.setQueryData<ActivityData>(key, original);
  expect(observeTicketIncarnation(client, "project", "ticket", "original")).toBe(false);
  expect(client.getQueryData<ActivityData>(key)).toEqual(original);
  let resolveOld!: (data: ActivityData) => void;
  const oldResponse = new Promise<ActivityData>((resolve) => {
    resolveOld = resolve;
  });
  const inFlight = client
    .fetchQuery<ActivityData>({ queryKey: key, queryFn: () => oldResponse })
    .catch(() => undefined);
  expect(observeTicketIncarnation(client, "project", "ticket", "replacement")).toBe(true);
  expect(client.getQueryData(factoryKeys.ticket("project", "ticket"))).toEqual({
    title: "Original",
  });
  const replacement = [event(position), ...(position === 0 ? [] : [event(0)])].map((item) => ({
    ...item,
    id: `replacement-${item.position}`,
    payload: { text: "Only replacement history" },
  }));
  const fresh = await readActivityPage({
    cached: client.getQueryData<ActivityData>(key),
    pageParam: null,
    loadsOlder: true,
    readPage: async () => ({ data: replacement, next_cursor: null }),
    readAfter: async () => ({ data: [], next_cursor: null }),
  });
  client.setQueryData<ActivityData>(key, { pages: [fresh], pageParams: [null] });
  resolveOld(cache());
  await inFlight;
  expect(observeTicketIncarnation(client, "project", "ticket", "replacement")).toBe(false);
  expect(client.getQueryData<ActivityData>(key)).toEqual({
    pages: [{ data: replacement, next_cursor: null, incarnation: "replacement" }],
    pageParams: [null],
  });
  client.clear();
});
