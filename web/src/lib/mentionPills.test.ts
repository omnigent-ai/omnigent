import { describe, expect, it } from "vitest";
import { mentionPillMarker, mentionPillMarkdown, parseMentionPillTitle } from "./mentionPills";

/** The link title inside a pill's markdown, which is what the renderer parses. */
function titleOf(markdown: string): string {
  return /"([^"]*)"\)$/.exec(markdown)![1]!;
}

describe("session pill titles", () => {
  it("carries the session's title, so its copy can name it", () => {
    const markdown = mentionPillMarkdown({
      kind: "session",
      id: "s_planning",
      title: "Fix CI; retry",
      isSubagent: false,
    });

    const target = parseMentionPillTitle(titleOf(markdown));

    expect(target).toEqual({
      kind: "session",
      id: "s_planning",
      isSubagent: false,
      title: "Fix CI; retry",
    });
    expect(mentionPillMarker(target!)).toBe('[Session: "Fix CI; retry" id=s_planning subagent=no]');
  });

  it("parses a hand-written link with no session title, and gives it no marker", () => {
    const target = parseMentionPillTitle("omnigent-mention:session:yes:s_child");

    expect(target).toEqual({ kind: "session", id: "s_child", isSubagent: true });
    expect(mentionPillMarker(target!)).toBeUndefined();
  });

  it("drops only a malformed title, and keeps the pill", () => {
    const target = parseMentionPillTitle("omnigent-mention:session:no:s_1;%E0%A4%A");

    expect(target).toEqual({ kind: "session", id: "s_1", isSubagent: false });
  });
});

describe("file pill markers", () => {
  it.each([
    ["omnigent-mention:file:README.md", "[Attached: README.md]"],
    ["omnigent-mention:file:src%2F", "[Attached: src/]"],
    ["omnigent-mention:file:src%2Fa.ts%3A3-9", "[Attached: src/a.ts:3-9]"],
  ])("rebuilds the sent path from %s", (title, marker) => {
    expect(mentionPillMarker(parseMentionPillTitle(title)!)).toBe(marker);
  });
});
