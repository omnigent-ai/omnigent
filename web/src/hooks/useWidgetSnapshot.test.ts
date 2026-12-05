import { afterEach, describe, expect, it, vi } from "vitest";
import type * as SessionJournal from "@/lib/sessionJournal";
import type { JournalEntry, JournalPage } from "@/lib/sessionJournal";

const fetchJournalPage =
  vi.fn<(id: string, query: Record<string, string>) => Promise<JournalPage>>();
vi.mock("@/lib/sessionJournal", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionJournal>()),
  fetchJournalPage: (id: string, query: Record<string, string>) => fetchJournalPage(id, query),
}));

const { loadWidgetJournal, WIDGET_JOURNAL_MAX_PAGES } = await import("./useWidgetSnapshot");

function entry(position: number, kind: JournalEntry["kind"] = "status"): JournalEntry {
  return {
    id: `je_${position}`,
    position,
    created_at: position,
    scheduled_task_run_id: null,
    step: "a",
    author: { type: "agent" },
    kind,
    content: {},
  };
}

function page(positions: number[], hasMore: boolean, planAt?: number): JournalPage {
  const data = positions.map((position) =>
    entry(position, position === planAt ? "plan" : "status"),
  );
  return {
    object: "list",
    data,
    first_id: data[0]?.id ?? null,
    last_id: data.at(-1)?.id ?? null,
    has_more: hasMore,
  };
}

afterEach(() => fetchJournalPage.mockReset());

describe("loadWidgetJournal", () => {
  it("reads older pages until it reaches the current plan, oldest entry first", async () => {
    fetchJournalPage
      .mockResolvedValueOnce(page([9, 8], true))
      .mockResolvedValueOnce(page([7, 6], true, 6));
    const entries = await loadWidgetJournal("conv_1");
    expect(entries.map((item) => item.position)).toEqual([6, 7, 8, 9]);
    expect(fetchJournalPage).toHaveBeenCalledTimes(2);
    expect(fetchJournalPage.mock.calls[1][1]).toMatchObject({ order: "desc", after: "je_8" });
  });

  it("stops at the last page or the page cap", async () => {
    fetchJournalPage.mockResolvedValueOnce(page([2, 1], false));
    await loadWidgetJournal("conv_1");
    expect(fetchJournalPage).toHaveBeenCalledTimes(1);

    fetchJournalPage.mockReset();
    fetchJournalPage.mockImplementation(async (_id, query) =>
      page([Number((query.after ?? "je_100").slice(3)) - 1], true),
    );
    await loadWidgetJournal("conv_1");
    expect(fetchJournalPage).toHaveBeenCalledTimes(WIDGET_JOURNAL_MAX_PAGES);
  });
});
