import { describe, expect, it } from "vitest";
import {
  describeOmnigentEventTrigger,
  keptOmnigentEventFilters,
  normalizeOmnigentEventTrigger,
  omnigentEventTriggerFromWire,
  sameOmnigentEventTrigger,
} from "./omnigentEventTriggers";

describe("omnigent event triggers", () => {
  it("drops events this client doesn't know and keeps other filters", () => {
    const config = omnigentEventTriggerFromWire({
      provider: "omnigent",
      events: ["turn.failed", "turn.someday"],
      labels: { team: "a" },
    });
    expect(config).toEqual({
      provider: "omnigent",
      events: ["turn.failed"],
      labels: { team: "a" },
    });
    expect(keptOmnigentEventFilters(config!)).toEqual(["labels"]);
    expect(omnigentEventTriggerFromWire(null)).toBeNull();
    expect(omnigentEventTriggerFromWire({ provider: "omnigent" })).toBeNull();
  });

  it("saves events in list order, without an empty title or an unset own-sessions flag", () => {
    expect(
      normalizeOmnigentEventTrigger({
        provider: "omnigent",
        events: ["ticket.ask", "turn.completed"],
        title_contains: "  ",
        include_own_sessions: false,
        project_ids: ["p1"],
      }),
    ).toEqual({
      provider: "omnigent",
      events: ["turn.completed", "ticket.ask"],
      project_ids: ["p1"],
    });
  });

  it("compares triggers as saved, whatever their key or event order", () => {
    expect(
      sameOmnigentEventTrigger(
        { provider: "omnigent", events: ["turn.failed", "turn.completed"], title_contains: "" },
        { events: ["turn.completed", "turn.failed"], provider: "omnigent" },
      ),
    ).toBe(true);
    expect(
      sameOmnigentEventTrigger(
        { provider: "omnigent", events: ["turn.failed"], title_contains: "bug" },
        { provider: "omnigent", events: ["turn.failed"] },
      ),
    ).toBe(false);
  });

  it("names up to two events and counts the rest", () => {
    expect(
      describeOmnigentEventTrigger({
        provider: "omnigent",
        events: ["turn.failed", "turn.completed"],
      }),
    ).toBe("Runs on Turn completed, Turn failed");
    expect(
      describeOmnigentEventTrigger({
        provider: "omnigent",
        events: ["turn.completed", "turn.failed", "input.requested", "ticket.ask"],
      }),
    ).toBe("Runs on Turn completed, Turn failed +2 more");
  });
});
