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
