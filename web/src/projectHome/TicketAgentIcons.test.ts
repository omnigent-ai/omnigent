import { describe, expect, it } from "vitest";
import { foldOrbLabel, involvedLabel, stackedOrbCount, ticketAgentOrbs } from "./TicketAgentIcons";

describe("ticketAgentOrbs", () => {
  it("gives each persona its own orb and groups other sessions by agent", () => {
    const orbs = ticketAgentOrbs([
      { agent_name: "claude-native-ui", harness: "claude-native", persona: "Lead" },
      { agent_name: "claude-native-ui", harness: "claude-native", persona: "Reviewer" },
      { agent_name: "claude-native-ui", harness: "claude-native", persona: "Reviewer" },
      { agent_name: "claude-native-ui", harness: "claude-native", persona: null },
      { agent_name: "claude-native-ui", harness: "claude-native" },
    ]);
    const keys = [...orbs.keys()];
    expect(keys.slice(0, 2)).toEqual(["persona:Lead", "persona:Reviewer"]);
    expect(keys).toHaveLength(3);
    expect(orbs.get("persona:Reviewer")).toEqual({ persona: "Reviewer" });
    expect("agent" in orbs.get(keys[2])!).toBe(true);
  });
});

describe("stackedOrbCount", () => {
  it("draws one orb each for up to three, else two and a +N, never more than three", () => {
    expect([0, 1, 2, 3, 4, 9].map((orbs) => stackedOrbCount(orbs))).toEqual([0, 1, 2, 3, 3, 3]);
    // Agents the server didn't list fold into the +N too.
    expect([0, 1, 2, 3].map((orbs) => stackedOrbCount(orbs, true))).toEqual([0, 2, 3, 3]);
  });
});

describe("foldOrbLabel", () => {
  // A cut list has an unknown size, so any number would undercount it; a "+3" for five known
  // agents plus more reads as exact, which the stack's count alone doesn't reveal.
  it("counts the hidden agents only when the list is complete", () => {
    expect([1, 3, 7].map((hidden) => foldOrbLabel(hidden, false))).toEqual(["+1", "+3", "+7"]);
    expect([0, 1, 3].map((hidden) => foldOrbLabel(hidden, true))).toEqual(["+", "+", "+"]);
    expect(involvedLabel(["Lead", "Reviewer", "Analyst"], true)).toBe(
      "Involved: Lead, Reviewer, Analyst, and others",
    );
  });
});
