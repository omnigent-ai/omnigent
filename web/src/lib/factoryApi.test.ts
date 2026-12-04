import { afterEach, describe, expect, it, vi } from "vitest";
import { listTicketEvents } from "./factoryApi";
import { authenticatedFetch } from "./identity";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));

afterEach(() => vi.resetAllMocks());

describe("listTicketEvents", () => {
  it.each([undefined, false, true])(
    "encodes event paging with newestFirst=%s",
    async (newestFirst) => {
      const page = { object: "list", data: [], next_cursor: null };
      vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(page)));

      await expect(
        listTicketEvents("project", "ticket", "4:cursor+part", newestFirst),
      ).resolves.toEqual(page);

      const [path] = vi.mocked(authenticatedFetch).mock.calls[0]!;
      const url = new URL(String(path), "https://example.test");
      expect(url.pathname).toBe("/v1/projects/project/tickets/ticket/events");
      expect(url.searchParams.get("after")).toBe("4:cursor+part");
      expect(url.searchParams.get("limit")).toBe("50");
      expect(url.searchParams.get("newest_first")).toBe(newestFirst ? "true" : null);
    },
  );
});
