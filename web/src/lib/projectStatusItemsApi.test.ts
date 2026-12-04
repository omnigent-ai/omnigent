import { describe, expect, it } from "vitest";

import { averagedWeekdaysText, type ProjectStatusItems } from "./projectStatusItemsApi";

function items(overrides: Partial<ProjectStatusItems>): ProjectStatusItems {
  return {
    object: "project.status_items",
    project_id: "p",
    metric: "daily_active_humans",
    unit: "count",
    range: "30d",
    member: null,
    since_day_utc: "2026-11-02",
    today_utc: "2026-12-01",
    available: true,
    total: 4.2,
    sample_size: 5,
    days: [],
    items: [],
    excluded: [],
    truncated: false,
    ...overrides,
  };
}

describe("averagedWeekdaysText", () => {
  it("names the first and last day averaged", () => {
    const text = averagedWeekdaysText(
      items({ averaged_from_day_utc: "2026-11-24", averaged_to_day_utc: "2026-11-30" }),
    );
    expect(text).toBe(" over 5 weekdays, 11-24 to 11-30");
  });

  it("names a single day once, in the singular", () => {
    const text = averagedWeekdaysText(
      items({
        sample_size: 1,
        averaged_from_day_utc: "2026-11-30",
        averaged_to_day_utc: "2026-11-30",
      }),
    );
    expect(text).toBe(" over 1 weekday, 11-30");
  });

  it("falls back to the count when an older server sends no days", () => {
    expect(averagedWeekdaysText(items({}))).toBe(" over 5 weekdays");
  });
});
