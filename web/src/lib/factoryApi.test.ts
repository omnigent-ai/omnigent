// Guard exact Kind acknowledgements at the HTTP boundary, including the empty-string lane.
import { afterEach, expect, it, vi } from "vitest";
import { serveFactoryHttp } from "@/test/factoryHttp";
import { ApiError } from "./sessionsApi";
import {
  createIdentity,
  updateIdentity,
  listCellTickets,
  listTickets,
  writeErrorMessage,
} from "./factoryApi";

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

it.each(["create", "update"] as const)(
  "shows a disallowed role agent's detail on %s (400)",
  async (action) => {
    const detail =
      "Choose one of this project's agents or a server agent; only the owner chooses one of their personal agents";
    serveFactoryHttp(() => Response.json({ detail }, { status: 400 }));
    const write =
      action === "create"
        ? createIdentity(PROJECT, { name: "Builder", instructions: "", agent_id: "personal-agent" })
        : updateIdentity(PROJECT, "role", { agent_id: "personal-agent" });
    const error = await write.catch((failure: unknown) => failure);
    expect(error).toMatchObject({ status: 400, message: detail });
    expect(writeErrorMessage(error)).toBe(detail);
  },
);
