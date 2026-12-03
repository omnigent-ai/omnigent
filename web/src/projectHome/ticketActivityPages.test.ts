import { describe, expect, it, vi } from "vitest";
import type { TicketEvent } from "@/lib/factoryApi";
import { readActivityPage, type ActivityData } from "./ticketActivityPages";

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
    const readAfter = vi.fn(async (_position: number, after: string | null) => {
      const position = after === null ? 6 : Number(after) + 1;
      return { data: [event(position)], next_cursor: String(position) };
    });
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
});
