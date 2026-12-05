import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { OmnigentAnalyticsEvent } from "@/lib/host";
import { setOmnigentHostConfig } from "@/lib/host";
import {
  beginOpenSpace,
  cancelOpenSpace,
  completeOpenSpace,
  forgetSpaceTelemetry,
  noteOpenSpaceCache,
} from "./spaceTelemetry";

let events: OmnigentAnalyticsEvent[];

beforeEach(() => {
  events = [];
  setOmnigentHostConfig({ analytics: (event) => events.push(event) });
});

afterEach(() => {
  forgetSpaceTelemetry();
  setOmnigentHostConfig({});
  vi.useRealTimers();
});

function interactions(kind: string) {
  return events.flatMap((event) =>
    event.type === "interaction_phase" && event.interactionKind === kind ? [event] : [],
  );
}

describe("open_space", () => {
  it("forgets an open that outlived its timeout, when a later open begins", () => {
    vi.useFakeTimers();
    beginOpenSpace("app-1", "link");
    vi.advanceTimersByTime(61_000);
    beginOpenSpace("app-2", "list");
    completeOpenSpace("app-1");

    expect(interactions("open_space")).toHaveLength(2);
  });

  it("completes at the frame's hello, named by entry and cache state", () => {
    beginOpenSpace("app-1", "link");
    noteOpenSpaceCache("app-1", "hit");
    completeOpenSpace("app-1");

    const [start, complete] = interactions("open_space");
    expect(start).toMatchObject({ phase: "start", name: "link" });
    expect(complete).toMatchObject({
      phase: "complete",
      status: "success",
      name: "link.hit",
    });
    expect(complete).toHaveProperty("durationMs");
    expect(complete?.interactionId).toBe(start?.interactionId);
  });

  it("labels a frame that mounted without cached content as a miss", () => {
    beginOpenSpace("app-1", "session_panel");
    completeOpenSpace("app-1");

    expect(interactions("open_space").at(-1)).toMatchObject({ name: "session_panel.miss" });
  });

  it("completes once, and a later hello for the same space does not complete it again", () => {
    beginOpenSpace("app-1", "list");
    completeOpenSpace("app-1");
    completeOpenSpace("app-1");

    expect(interactions("open_space")).toHaveLength(2);
  });

  it("replaces an open in progress with a fresh one, and completes only the fresh one", () => {
    beginOpenSpace("app-1", "link");
    beginOpenSpace("app-1", "session_panel");
    completeOpenSpace("app-1");

    expect(interactions("open_space").map((event) => event.name)).toEqual([
      "link",
      "session_panel",
      "session_panel.miss",
    ]);
    const [stale, fresh, completion] = interactions("open_space");
    expect(completion?.interactionId).toBe(fresh?.interactionId);
    expect(completion?.interactionId).not.toBe(stale?.interactionId);
  });

  it("completes nothing for an open cancelled before its frame", () => {
    beginOpenSpace("app-1", "sidebar");
    cancelOpenSpace("app-1");
    completeOpenSpace("app-1");

    expect(interactions("open_space")).toHaveLength(1);
  });

  it("drops an open whose frame came only after the timeout", () => {
    vi.useFakeTimers();
    beginOpenSpace("app-1", "link");
    vi.advanceTimersByTime(61_000);
    completeOpenSpace("app-1");

    expect(interactions("open_space")).toHaveLength(1);
  });
});
