import { afterEach, describe, expect, it, vi } from "vitest";
import {
  getTicketCounts,
  listCellTickets,
  listTicketEvents,
  listTicketLanes,
  ticketGroupings,
  type FactorySettings,
} from "./factoryApi";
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

// An empty filter value selects tickets without one, so it must reach the server.
describe("Factory filtered reads", () => {
  const PROJECT = "/v1/projects/p1";

  async function requestedPath(read: () => Promise<unknown>): Promise<string> {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response("{}"));
    await read();
    const [path] = vi.mocked(authenticatedFetch).mock.calls[0]!;
    return String(path);
  }

  it.each([
    [{ group: "kind", value: "" }, null, `${PROJECT}/tickets?stage_id=open&kind=&limit=10`],
    [
      { group: "owner", value: "BuildBot" },
      "f1.a+b/c=",
      `${PROJECT}/tickets?stage_id=open&owner=BuildBot&after=f1.a%2Bb%2Fc%3D&limit=10`,
    ],
  ] as const)("lists a cell for %o after %s", async (filter, after, path) => {
    expect(await requestedPath(() => listCellTickets("p1", "open", filter, after))).toBe(path);
  });

  it("repeats each counted value, keeping the empty one", async () => {
    expect(await requestedPath(() => getTicketCounts("p1", "assignee", ["r1", ""]))).toBe(
      `${PROJECT}/tickets/counts?group=assignee&value=r1&value=`,
    );
  });

  it.each([
    [null, `${PROJECT}/tickets/lanes?group=kind`],
    ["next", `${PROJECT}/tickets/lanes?group=kind&after=next`],
  ])("lists lanes after %s", async (after, path) => {
    expect(await requestedPath(() => listTicketLanes("p1", "kind", after))).toBe(path);
  });

  it.each([
    [true, ["kind", "owner", "assignee"], ["owner", "assignee", "kind"]],
    [true, ["assignee", "kind", "other"], ["assignee", "kind"]],
    // Without the exact-groups list, nothing is known to compare exactly.
    [true, undefined, []],
    [false, ["owner", "assignee", "kind"], []],
    [undefined, undefined, []],
  ])("offers groupings for ticket_filters=%s and exact groups %o", (filters, exact, groupings) => {
    const settings: FactorySettings = {
      enabled: true,
      mandate: "",
      stages: { stages: [] },
      permission_level: 0,
      ticket_filters: filters,
      ticket_filter_groups: exact,
    };
    expect(ticketGroupings(settings)).toEqual(groupings);
  });
});
