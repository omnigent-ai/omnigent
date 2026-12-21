import { describe, expect, it } from "vitest";
import { homeProjectLeadIssue } from "./homeProjectLead";

describe("homeProjectLeadIssue", () => {
  const issue = (
    harness: string | null,
    permissionMode: string | undefined,
    modesSaved = true,
    agentName = "the agent",
  ) => homeProjectLeadIssue({ harness, agentName, permissionMode, modesSaved });

  it.each([
    ["a harness with a role default", "claude-native", undefined],
    ["a harness with a role default and no saved modes", "codex-native", undefined, false],
    ["a saved mode Factory offers", "cursor-native", "ask"],
    ["an agent that isn't native", null, undefined],
  ])("lets the Lead start with %s", (_case, harness, mode, modesSaved = true) => {
    expect(issue(harness, mode, modesSaved)).toBeNull();
  });

  it.each(["pi-native", "antigravity-native"])(
    "refuses %s, whose roles have no mode to start in",
    (harness) => {
      expect(issue(harness, undefined, true, "Pi")).toBe(
        "A project’s Lead can’t run on Pi yet. Choose another agent.",
      );
    },
  );

  it("names the modes Factory offers when none is saved", () => {
    expect(issue("cursor-native", undefined, true, "Cursor")).toBe(
      "A project’s Lead on Cursor needs the Ask, Plan, or Auto-review permission mode. Choose one to continue.",
    );
  });

  it("refuses a harness with offered modes on a server that can't save one", () => {
    expect(issue("devin-native", undefined, false, "Devin")).toBe(
      "A project’s Lead can’t run on Devin yet. Choose another agent.",
    );
  });
});
