// @vitest-environment node
import { describe, expect, it } from "vitest";

import { composeSpaceBuildPrompt, spaceNameFrom } from "./spaceBuild";

// The derived name is the observable.
describe("spaceNameFrom", () => {
  it.each([
    ["Build a reading list for my team: books with title and author.", "Reading list for my team"],
    [
      "Please make me an incident tracker for on-call, with severity",
      "Incident tracker for on-call",
    ],
    ["weekly KPI story from a table", "Weekly KPI story from a table"],
    ["A weekly KPI story from a table", "A weekly KPI story from a table"],
    [
      "I want a launch checklist with owners and due dates and reminders for everyone",
      "Launch checklist with owners and due dates and reminders",
    ],
    ["Incident tracker for my team…", "Incident tracker for my team"],
    ["Incident tracker... with owners", "Incident tracker"],
    ["I'd like a board for my team's OKRs", "Board for my team's OKRs"],
    ["Track e.g. bugs per team. Then more.", "Track e.g. bugs per team"],
    ["A U.S. holiday calendar", "A U.S. holiday calendar"],
    ["https://example.com/data.csv as a chart", "https://example.com/data.csv as a chart"],
    ["Hi, can you build a release tracker?", "Release tracker"],
    ["Notes!!!", "Notes"],
    [
      "Track the flaky tests our team owns and who is fixing each of the nightly suite failures",
      "Track the flaky tests our team owns and who is fixing",
    ],
    ["Plan A", "Plan A"],
    ["Doctor Who", "Doctor Who"],
    ["...", "New space"],
    ["   ", "New space"],
  ])("names %j %j", (description, name) => {
    expect(spaceNameFrom(description)).toBe(name);
  });

  it("stops at a whole word within the length budget", () => {
    const name = spaceNameFrom(`A ${"verylongword ".repeat(10)}tracker`);

    expect(name.length).toBeLessThanOrEqual(60);
    expect(name.endsWith("verylongword")).toBe(true);
  });
});

describe("composeSpaceBuildPrompt", () => {
  const APP = { id: "app-1", name: "Reading list" };

  it("starts with a short note naming the space and the skill, then the description", () => {
    const prompt = composeSpaceBuildPrompt(APP, "  A reading list with title and author  ");
    const [note, description] = prompt.split("\n\n");

    expect(note.startsWith("Load the space skill and follow it.")).toBe(true);
    expect(note).toContain('"Reading list" (space_id app-1)');
    expect(note).toContain("host doesn't support spaces yet");
    expect(note.length).toBeLessThan(400);
    expect(description).toBe("A reading list with title and author");
  });

  it("leaves a blank space's prompt ready for the description, without an empty heading", () => {
    const prompt = composeSpaceBuildPrompt(APP);

    expect(prompt).toContain("from my description below");
    expect(prompt).not.toMatch(/description:\s*$/i);
    expect(prompt.endsWith("\n\n")).toBe(true);
  });
});
