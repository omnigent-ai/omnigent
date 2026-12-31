// Guards shared scans against partial failures, lost page caps and dropped abort signals.
import { afterEach, expect, it, vi } from "vitest";
import { listBoardReaderSharedProjects } from "./factoryApi";

afterEach(() => vi.unstubAllGlobals());

it.each(["cycle", "refused"])(
  "rejects %s shared-project pages instead of returning part of the list",
  async (failure) => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json({ data: [{ id: "first", name: "First Team" }], next_cursor: "next" }),
      )
      .mockResolvedValueOnce(
        failure === "cycle"
          ? Response.json({ data: [], next_cursor: "next" })
          : Response.json({ error: { message: "Access refused" } }, { status: 403 }),
      );
    vi.stubGlobal("fetch", fetch);
    await expect(listBoardReaderSharedProjects()).rejects.toThrow(
      failure === "cycle" ? "Shared project paging did not advance" : "Access refused",
    );
    expect(fetch).toHaveBeenCalledTimes(2);
  },
);

it("returns the first 1,000 projects after five pages with a remaining cursor", async () => {
  const signal = new AbortController().signal;
  const fetch = vi.fn().mockImplementation(async (_input, init: RequestInit) => {
    expect(init.signal).toBe(signal);
    const page = fetch.mock.calls.length;
    return Response.json({
      data: Array.from({ length: 200 }, (_, index) => ({
        id: `shared-${page}-${index}`,
        name: `Team ${page}-${index}`,
      })),
      next_cursor: page < 6 ? `page-${page + 1}` : null,
    });
  });
  vi.stubGlobal("fetch", fetch);
  const result = await listBoardReaderSharedProjects(signal);
  expect(fetch).toHaveBeenCalledTimes(5);
  expect(result.truncated).toBe(true);
  expect(result.projects).toHaveLength(1000);
  expect(result.projects.at(-1)?.id).toBe("shared-5-199");
});
