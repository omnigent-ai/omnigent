// Guards how the automations form reads, saves and describes an Omnigent event trigger.
import { describe, expect, it } from "vitest";
import {
  describeOmnigentEventTrigger,
  keptOmnigentEventFilters,
  keptOmnigentEvents,
  normalizeOmnigentEventTrigger,
  omnigentEventTriggerFromWire,
  sameOmnigentEventTrigger,
} from "./omnigentEventTriggers";

describe("omnigent event triggers", () => {
  it("keeps events this client doesn't offer, and other filters, through a save", () => {
    const config = omnigentEventTriggerFromWire({
      provider: "omnigent",
      events: ["turn.someday", "turn.failed"],
      labels: { team: "a" },
    })!;
    expect(keptOmnigentEventFilters(config)).toEqual(["labels"]);
    expect(keptOmnigentEvents(config)).toEqual(["turn.someday"]);
    expect(
      normalizeOmnigentEventTrigger({ ...config, events: [...config.events, "turn.completed"] }),
    ).toEqual({
      provider: "omnigent",
      events: ["turn.completed", "turn.failed", "turn.someday"],
      labels: { team: "a" },
    });
    expect(describeOmnigentEventTrigger(config)).toBe("Runs on Turn failed, turn.someday");
    expect(omnigentEventTriggerFromWire(null)).toBeNull();
    expect(omnigentEventTriggerFromWire({ provider: "omnigent" })).toBeNull();
    expect(omnigentEventTriggerFromWire({ provider: "other", events: ["turn.failed"] })).toBeNull();
  });

  it("saves events in list order, without an empty title or an unset own-sessions flag", () => {
    expect(
      normalizeOmnigentEventTrigger({
        provider: "omnigent",
        events: ["ticket.ask", "turn.completed"],
        title_contains: "",
        include_own_sessions: false,
        project_ids: ["p1"],
      }),
    ).toEqual({
      provider: "omnigent",
      events: ["turn.completed", "ticket.ask"],
      project_ids: ["p1"],
    });
    expect(
      describeOmnigentEventTrigger({
        provider: "omnigent",
        events: ["ticket.ask", "turn.completed", "turn.failed", "input.requested"],
      }),
    ).toBe("Runs on Turn completed, Turn failed +2 more");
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
    // The server matches a title's spaces, so a blank or padded saved title is an edit away.
    for (const [saved, typed] of [
      [" ", ""],
      [" deploy ", "deploy"],
    ]) {
      expect(
        sameOmnigentEventTrigger(
          { provider: "omnigent", events: ["turn.failed"], title_contains: typed },
          { provider: "omnigent", events: ["turn.failed"], title_contains: saved },
        ),
      ).toBe(false);
    }
    // Saved as typed, even all spaces, so an untouched filter is no change.
    for (const title of [" deploy ", " "]) {
      const saved = {
        provider: "omnigent" as const,
        events: ["turn.failed"],
        title_contains: title,
      };
      expect(normalizeOmnigentEventTrigger(saved).title_contains).toBe(title);
      expect(sameOmnigentEventTrigger(normalizeOmnigentEventTrigger(saved), saved)).toBe(true);
      expect(
        normalizeOmnigentEventTrigger({ ...saved, events: [...saved.events, "turn.completed"] })
          .title_contains,
      ).toBe(title);
    }
  });
});
