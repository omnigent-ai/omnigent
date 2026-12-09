import { describe, expect, it } from "vitest";

import { retrySummary } from "./AutomationRetryField";

describe("retrySummary", () => {
  it.each([
    [0, "Off"],
    [1, "1 retry"],
    [3, "3 retries"],
  ])("describes %i retries", (maxRetries, expected) => {
    expect(retrySummary(maxRetries)).toBe(expected);
  });
});
