// Tests for how the idle archive setting reads: its summary and idle time labels.
import { describe, expect, it } from "vitest";

import { idleArchiveSummary, idleTimeLabel } from "./AutomationIdleArchiveField";

describe("idleArchiveSummary", () => {
  it.each([
    [null, "Off"],
    [1, "After 1 minute idle"],
    [45, "After 45 minutes idle"],
    [60, "After 1 hour idle"],
    [90, "After 90 minutes idle"],
    [480, "After 8 hours idle"],
    [4320, "After 3 days idle"],
  ])("describes %s minutes", (minutes, expected) => {
    expect(idleArchiveSummary(minutes)).toBe(expected);
  });

  it("names a time in its largest whole unit", () => {
    expect(idleTimeLabel(2 * 24 * 60)).toBe("2 days");
    expect(idleTimeLabel(25 * 60)).toBe("25 hours");
  });
});
