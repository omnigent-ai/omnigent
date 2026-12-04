import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { OmnigentAnalyticsEvent } from "@/lib/host";
import { setOmnigentHostConfig } from "@/lib/host";
import {
  beginBuildSpace,
  beginOpenSpace,
  cancelOpenSpace,
  completeBuildSpace,
  completeOpenSpace,
  failBuildSpace,
  forgetSpaceTelemetry,
  noteOpenSpaceCache,
  startSpaceActionTiming,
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

describe("build_space", () => {
  it("completes successfully when the first revision renders, with no timeout", () => {
    vi.useFakeTimers();
    beginBuildSpace("space-1", Date.now());
    vi.advanceTimersByTime(3 * 60 * 60 * 1000);
    completeBuildSpace("space-1");

    expect(interactions("build_space")).toMatchObject([
      { phase: "start" },
      { phase: "complete", status: "success" },
    ]);
  });

  it("fails when the draft is discarded", () => {
    beginBuildSpace("space-1");
    failBuildSpace("space-1");

    expect(interactions("build_space").at(-1)).toMatchObject({
      phase: "complete",
      status: "failure",
    });
  });

  it("leaves a build with neither outcome open, and is not reported as failed", () => {
    beginBuildSpace("space-1");

    expect(interactions("build_space")).toHaveLength(1);
  });

  it("does nothing for a space with no build", () => {
    completeBuildSpace("space-2");
    failBuildSpace("space-2");

    expect(events).toEqual([]);
  });
});

describe("space_action", () => {
  it("names a delivered action by its outcome, with its duration", () => {
    const settle = startSpaceActionTiming();
    settle("delivered");
    settle("refused");

    const complete = interactions("space_action").filter((event) => event.phase === "complete");
    expect(complete).toHaveLength(1);
    expect(complete[0]).toMatchObject({ status: "success", name: "delivered" });
  });
});
