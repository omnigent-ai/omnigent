// Guard exact Kind acknowledgements at the HTTP boundary, including the empty-string lane.
import { afterEach, expect, it, vi } from "vitest";
import { serveFactoryHttp } from "@/test/factoryHttp";
import { ApiError } from "./sessionsApi";
import { listCellTickets, listTickets } from "./factoryApi";

const PROJECT = "0123456789abcdef0123456789abcdef";

afterEach(() => vi.unstubAllGlobals());

it.each([
  { kind: "bug", ack: undefined },
  { kind: "bug", ack: { group: "owner", value: "bug" } },
  { kind: "", ack: { group: "kind", value: "bug" } },
])("refuses an unapplied kind '$kind' with acknowledgement $ack", async ({ kind, ack }) => {
  serveFactoryHttp(() => Response.json({ data: [], next_cursor: null, ...ack }));
  await Promise.all(
    [
      listTickets(PROJECT, "open", null, { kind }),
      listCellTickets(PROJECT, "open", { group: "kind", value: kind }, null),
    ].map(async (read) => {
      await expect(read).rejects.toBeInstanceOf(ApiError);
      await expect(read).rejects.toMatchObject({
        status: 409,
        message: "This server can't filter tickets by Kind.",
      });
    }),
  );
});

it.each([undefined, [], [1], [0, 1, 4], ["0", "1"]])(
  "refuses missing or mismatched Priority echoes %s on every stage response",
  async (applied_priorities) => {
    const requests = serveFactoryHttp(() =>
      Response.json({ data: [], stages: [], lanes: [], next_cursor: null, applied_priorities }),
    );
    const { getReadState, getTicketSummary, getTicketCounts } = await import("./factoryApi");
    const actions = { priority: [0, 1] };
    await Promise.all(
      [
        listTickets(PROJECT, "open", null, actions),
        getReadState(PROJECT, "open", null, actions),
        getTicketSummary(PROJECT, actions),
        getTicketCounts(PROJECT, null, [], undefined, actions),
      ].map(async (read) =>
        expect(read).rejects.toMatchObject({
          status: 409,
          message: "This server can't filter tickets by Priority.",
        }),
      ),
    );
    expect(requests).toHaveLength(4);
    expect(requests.every((url) => url.searchParams.getAll("priority").join() === "0,1")).toBe(
      true,
    );
  },
);

it("accepts exactly applied priorities in any echo order and separates cached selections", async () => {
  serveFactoryHttp(() =>
    Response.json({ data: [], next_cursor: null, applied_priorities: [1, 0] }),
  );
  await expect(listTickets(PROJECT, "open", null, { priority: [0, 1, 0] })).resolves.toMatchObject({
    data: [],
  });
  const { factoryKeys } = await import("./factoryApi");
  expect(factoryKeys.boardView(PROJECT, "viewer", { priority: [0, 1] })).not.toEqual(
    factoryKeys.boardView(PROJECT, "viewer", { priority: [1] }),
  );
  expect(factoryKeys.boardView(PROJECT, "viewer", { priority: [1, 0] })).toEqual(
    factoryKeys.boardView(PROJECT, "viewer", { priority: [0, 1] }),
  );
});
