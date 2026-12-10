import { describe, expect, it } from "vitest";

import { tasksRequestSelectsTab } from "./sessionTasksActions";

describe("tasksRequestSelectsTab", () => {
  it.each([
    ["session-open", false, true],
    ["first-plan", false, true],
    ["click", false, true],
    ["session-open", true, false],
    ["first-plan", true, true],
    ["click", true, true],
  ] as const)("%s with the tabs sidebar %s: %s", (requestedBy, tabsSidebar, selects) => {
    expect(tasksRequestSelectsTab(requestedBy, tabsSidebar)).toBe(selects);
  });
});
