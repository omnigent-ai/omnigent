import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { refreshAnsweredSessions } from "@/lib/answeredSessionRefresh";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";

function listPage(ids: string[]) {
  return {
    pages: [{ data: ids.map((id) => ({ id })), next_cursor: null }],
    pageParams: [undefined],
  };
}

function rosterPage(activeSessionIds: (string | null)[]) {
  return {
    data: activeSessionIds.map((active_session_id, index) => ({
      id: `identity_${index}`,
      active_session_id,
    })),
  };
}

function isInvalidated(client: QueryClient, queryKey: readonly unknown[]): boolean {
  return client.getQueryCache().find({ queryKey, exact: true })?.state.isInvalidated === true;
}

describe("refreshAnsweredSessions", () => {
  it("re-reads only the rows, lists and rosters that hold an affected session", async () => {
    const client = new QueryClient();
    const refetched: string[] = [];
    for (const id of ["conv_child", "conv_parent", "conv_other"]) {
      // No observer, as when the Team tab is closed; a fetched row is still refetched.
      client.getQueryCache().build(client, {
        queryKey: ["conversation-backfill", id],
        queryFn: () => {
          refetched.push(id);
          return { id };
        },
      });
      client.setQueryData(["conversation-backfill", id], { id });
    }
    client.setQueryData(["conversations", { visibility: "mine" }], listPage(["conv_parent"]));
    client.setQueryData(["conversations", { visibility: "shared" }], listPage(["conv_other"]));
    client.setQueryData(["pinned-conversations"], { conversations: [{ id: "conv_child" }] });
    client.setQueryData(["project-sessions", "alpha"], listPage(["conv_child"]));
    client.setQueryData(["factory", "proj_alpha", "identities"], rosterPage(["conv_parent"]));
    client.setQueryData(["factory", "proj_beta", "identities"], rosterPage(["conv_other", null]));

    await refreshAnsweredSessions(client, ["conv_child", "conv_parent"]);

    expect(refetched.sort()).toEqual(["conv_child", "conv_parent"]);
    expect(isInvalidated(client, ["conversations", { visibility: "mine" }])).toBe(true);
    expect(isInvalidated(client, ["conversations", { visibility: "shared" }])).toBe(false);
    expect(isInvalidated(client, ["pinned-conversations"])).toBe(true);
    expect(isInvalidated(client, ["project-sessions", "alpha"])).toBe(true);
    expect(isInvalidated(client, ["factory", "proj_alpha", "identities"])).toBe(true);
    expect(isInvalidated(client, ["factory", "proj_beta", "identities"])).toBe(false);
  });

  it("leaves snapshot lists alone, since they are not live", async () => {
    const client = new QueryClient();
    const snapshotKey = ["conversations", "snapshot"];
    client
      .getQueryCache()
      .build(client, { queryKey: snapshotKey, meta: { snapshot: true } })
      .setState({ data: listPage(["conv_child"]), status: "success" });

    await refreshAnsweredSessions(client, ["conv_child"]);

    expect(isInvalidated(client, snapshotKey)).toBe(false);
  });

  it("re-sends the watch-set so the updates socket snapshots it now", async () => {
    const client = new QueryClient();
    const refreshWatched = vi
      .spyOn(sessionUpdatesSocket, "refreshWatched")
      .mockImplementation(() => undefined);

    await refreshAnsweredSessions(client, ["conv_child"]);

    expect(refreshWatched).toHaveBeenCalledTimes(1);
    refreshWatched.mockRestore();
  });

  it("does nothing when no session is affected", async () => {
    const client = new QueryClient();
    client.setQueryData(["conversation-backfill", "conv_other"], { id: "conv_other" });
    const refreshWatched = vi
      .spyOn(sessionUpdatesSocket, "refreshWatched")
      .mockImplementation(() => undefined);

    await refreshAnsweredSessions(client, []);

    expect(isInvalidated(client, ["conversation-backfill", "conv_other"])).toBe(false);
    expect(refreshWatched).not.toHaveBeenCalled();
    refreshWatched.mockRestore();
  });
});
