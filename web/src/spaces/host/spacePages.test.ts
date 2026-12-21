// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  composeSpaceContextPrompt,
  spaceBoardNewSessionUrl,
  spaceBoardPath,
  spaceNewSessionUrl,
  spaceSessionUrl,
} from "./spacePages";

const APP = { id: "app-1", name: 'Team "board"' };

function parse(path: string): URL {
  return new URL(path, "https://omnigent.example.com");
}

describe("space pages", () => {
  it("appends a note naming the space and the space skill", () => {
    const prompt = composeSpaceContextPrompt("  Summarize the card  ", APP);

    expect(prompt.startsWith("Summarize the card\n\n---\n")).toBe(true);
    expect(prompt).toContain('"Team \\"board\\"" (space_id app-1)');
    expect(prompt).toContain("Load the space skill and follow it.");
    expect(prompt).toContain("name what's missing, and stop");
    expect(prompt).not.toMatch(/token|Authorization|mcp/i);
  });

  it("opens New session with the prompt as typed", () => {
    const url = parse(spaceNewSessionUrl("Line one\nLine & two"));

    expect(url.pathname).toBe("/");
    expect(url.searchParams.get("prompt")).toBe("Line one\nLine & two");
  });

  it("opens New session without a prompt parameter for an empty prompt", () => {
    expect(spaceNewSessionUrl("")).toBe("/");
  });

  it("opens a session at its conversation path", () => {
    expect(spaceSessionUrl("s_1")).toBe("/c/s_1");
  });

  it("opens New session from the space, marked with the space", () => {
    const url = parse(spaceBoardNewSessionUrl("app/1", "Refresh"));

    expect(url.pathname).toBe("/");
    expect(url.searchParams.get("prompt")).toBe("Refresh");
    expect(url.searchParams.get("space_start")).toBe("app/1");
    expect(url.searchParams.has("return_to")).toBe(false);
  });

  it("encodes the space in its page path", () => {
    expect(spaceBoardPath("app/1")).toBe("/space/app%2F1");
  });
});
