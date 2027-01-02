// Which agents and modes can start a home-composer project's Lead, and what the composer says.
import { describe, expect, it } from "vitest";
import { homeProjectFallbackMode, homeProjectLeadIssue } from "./homeProjectLead";

describe("homeProjectLeadIssue", () => {
  const issue = (
    harness: string | null,
    permissionMode: string | undefined,
    modesSaved = true,
    agentName = "the agent",
  ) => homeProjectLeadIssue({ harness, agentName, permissionMode, modesSaved, roleModes: {} });

  it.each([
    ["a harness with a role default", "claude-native", undefined],
    ["a harness with a role default and no saved modes", "codex-native", undefined, false],
    ["a saved mode Factory offers", "cursor-native", "ask"],
    ["an agent that isn't native", null, undefined],
    ["an ACP harness, whose roles ask by default", "antigravity-acp", undefined],
  ])("lets the Lead start with %s", (_case, harness, mode, modesSaved = true) => {
    expect(issue(harness, mode, modesSaved)).toBeNull();
  });

  it.each(["pi-native", "antigravity-native"])(
    "refuses %s where the server declares no role mode for it",
    (harness) => {
      expect(issue(harness, undefined, true, "Pi")).toBe(
        "A project’s Lead can’t run on Pi yet. Choose a Claude or Codex agent.",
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
      "A project’s Lead can’t run on Devin yet. Choose a Claude or Codex agent.",
    );
  });
});

describe("homeProjectFallbackMode", () => {
  // The server's AUTOMATIC_REVIEW_PERMISSION_MODES.
  it.each([
    ["claude-native", "auto"],
    ["codex-native", "approve-for-me"],
    ["cursor-native", "auto-review"],
    ["devin-native", "smart"],
  ])("uses %s's automatic-review mode", (harness, mode) => {
    expect(homeProjectFallbackMode(harness, true)).toBe(mode);
  });

  it("uses the harness default where a project can't save a reviewed mode", () => {
    expect(homeProjectFallbackMode("claude-native", false)).toBe("default");
    expect(homeProjectFallbackMode("antigravity-native", true)).toBe("default");
    // An ACP harness the server declares no role mode for keeps its default, which asks.
    expect(homeProjectFallbackMode("antigravity-acp", true)).toBe("default");
  });

  it("uses an ACP harness's Accept edits once the server declares its role modes", () => {
    const roleModes = { "antigravity-acp": "default" };
    expect(homeProjectFallbackMode("antigravity-acp", true, roleModes)).toBe("acceptEdits");
    expect(homeProjectFallbackMode("antigravity-acp", false, roleModes)).toBe("default");
  });
});
