// Guards against publishing an incomplete picker when shared-project paging fails.
import { afterEach, expect, it, vi } from "vitest";
import { listAllSharedFactoryProjects } from "./factoryApi";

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
    await expect(listAllSharedFactoryProjects()).rejects.toThrow(
      failure === "cycle" ? "Shared project paging did not advance" : "Access refused",
    );
    expect(fetch).toHaveBeenCalledTimes(2);
  },
);
