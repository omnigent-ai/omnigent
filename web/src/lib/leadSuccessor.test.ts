import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

import {
  applyStreamedSuccessor,
  resolveCurrentLead,
  SUCCESSOR_LABEL_KEY,
  successorOf,
} from "./leadSuccessor";
import type { Session } from "./types";

const rolledOverTo = (successor: string) => ({ labels: { [SUCCESSOR_LABEL_KEY]: successor } });

describe("lead successor", () => {
  it("reads the successor label", () => {
    expect(successorOf(rolledOverTo("b"))).toBe("b");
    expect(successorOf({ labels: {} })).toBeNull();
    expect(successorOf({ labels: { [SUCCESSOR_LABEL_KEY]: "" } })).toBeNull();
    expect(successorOf(null)).toBeNull();
  });

  it("follows a chain of rollovers to the current Lead", async () => {
    const chain: Record<string, { labels: Record<string, string> }> = {
      b: rolledOverTo("c"),
      c: rolledOverTo("d"),
      d: { labels: {} },
    };
    const read = vi.fn(async (id: string) => chain[id]);
    expect(await resolveCurrentLead("b", read)).toBe("d");
    expect(read.mock.calls.map(([id]) => id)).toEqual(["b", "c", "d"]);
  });

  it("stops at a successor it can't read, and on a loop", async () => {
    const unreadable = async (id: string) => {
      if (id === "c") throw new Error("not found");
      return rolledOverTo("c");
    };
    expect(await resolveCurrentLead("b", unreadable)).toBe("c");
    const loop = async (id: string) => rolledOverTo(id === "b" ? "c" : "b");
    expect(await resolveCurrentLead("b", loop)).toBe("c");
  });

  it("copies a streamed successor into the open session's snapshot", () => {
    const queryClient = new QueryClient();
    const session = { id: "a", labels: { "omnigent.project_identity_id": "orchestrator" } };
    queryClient.setQueryData(["session", "a"], session as unknown as Session);
    applyStreamedSuccessor(queryClient, { id: "a", labels: { other: "x" } });
    expect(queryClient.getQueryData(["session", "a"])).toBe(session);
    applyStreamedSuccessor(queryClient, { id: "a", ...rolledOverTo("b") });
    expect(queryClient.getQueryData<Session>(["session", "a"])?.labels).toEqual({
      "omnigent.project_identity_id": "orchestrator",
      [SUCCESSOR_LABEL_KEY]: "b",
    });
    // A session that isn't cached stays uncached.
    applyStreamedSuccessor(queryClient, { id: "z", ...rolledOverTo("b") });
    expect(queryClient.getQueryData(["session", "z"])).toBeUndefined();
  });
});
