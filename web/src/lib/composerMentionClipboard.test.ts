import { describe, expect, it } from "vitest";
import { copyMentionSelection, readMentionClipboard } from "./composerMentionClipboard";
import { mergeTaggedDrafts, sessionMentionMarker } from "./composerMentions";
import { mentionPillMarkdown, parseMentionPillTitle } from "./mentionPills";

const plan = { id: "session_one", title: "Planning session", isSubagent: false };
const marker = sessionMentionMarker(plan);

function chip(token: string, value: string): string {
  const element = document.createElement("span");
  element.setAttribute("data-omnigent-token", token);
  element.setAttribute("data-omnigent-mention", value);
  element.textContent = token;
  return element.outerHTML;
}

function clipboard() {
  const data = new Map<string, string>();
  return {
    data,
    transfer: {
      setData: (type: string, value: string) => data.set(type, value),
    } as unknown as DataTransfer,
  };
}

describe("mention clipboard", () => {
  it("keeps old session titles and drops only a malformed optional title", () => {
    expect(parseMentionPillTitle("omnigent-mention:session:no:scope:one")).toEqual({
      kind: "session",
      id: "scope:one",
      isSubagent: false,
    });
    expect(parseMentionPillTitle("omnigent-mention:session:yes:scope:one:title=%ZZ:bad")).toEqual({
      kind: "session",
      id: "scope:one",
      isSubagent: true,
    });
    const title = "Plan *details*";
    const markdown = mentionPillMarkdown({
      kind: "session",
      id: "scope:one",
      isSubagent: true,
      title,
    });
    expect(parseMentionPillTitle(markdown.match(/"(omnigent-mention:[^"]+)"/)?.[1])).toEqual({
      kind: "session",
      id: "scope:one",
      isSubagent: true,
      title,
    });
  });

  it("copies complete tokens only and scans attachment prefixes", () => {
    const { data, transfer } = clipboard();
    const mentions = {
      files: [{ path: "docs/a.ts", isDir: false }],
      sessions: [{ ...plan, title: "Plan" }],
      attachments: [{ token: "@Plan.png", file: new File([""], "Plan.png") }],
    };
    const text = "@Plan.png @Plan @docs/a.ts";
    expect(copyMentionSelection(transfer, text, 0, 9, mentions)).toBe(false);
    expect(copyMentionSelection(transfer, text, 0, text.length - 3, mentions)).toBe(true);
    expect(data.get("text/plain")).toBe("@Plan.png @Plan @docs/a");
    expect(data.get("text/html")).not.toContain("[Attached:");
    expect(
      readMentionClipboard(data.get("text/plain")!, data.get("text/html")!)?.mentions.sessions[0]
        ?.id,
    ).toBe(plan.id);
  });

  it("aligns whitespace across messages and resolves collisions", () => {
    const other = { ...plan, id: "other_id", isSubagent: true };
    const html = `<p>Literal @Planning session</p><p>Ask ${chip("@Planning session", marker)}, then ${chip("@Planning session", sessionMentionMarker(other))}.</p>`;
    const draft = readMentionClipboard(
      "Literal @Planning session\r\nAsk @Planning session, then @Planning session.",
      html,
    );
    expect(draft?.text).toBe(
      "Literal @Planning session\nAsk @Planning session, then @Planning session (other_).",
    );
    expect(draft?.mentions.sessions.map((session) => session.id)).toEqual([plan.id, other.id]);
  });

  it("recovers folders and ranges and derives labels from markers", () => {
    const draft = readMentionClipboard(
      "@src/ @fake @Lie",
      `${chip("@src/", "[Attached: src/]")} ${chip("@fake", "[Attached file: src/a.ts:3-9]")} ${chip("@Lie", marker)}`,
    );
    expect(draft?.text).toBe("@src/ @src/a.ts:3-9 @Planning session");
    expect(draft?.mentions.files).toEqual([
      { path: "src", isDir: true, token: "@src/" },
      { path: "src/a.ts", isDir: false, lineRange: { start: 3, end: 9 }, token: "@src/a.ts:3-9" },
    ]);
  });

  it.each([
    "../secret",
    "src/../secret:1-2",
    "src/..:3-4",
    "src\\..\\secret",
    "~/secret",
    "/etc/secret",
    "C:\\secret",
    "C:..\\secret",
    "\\secret",
  ])("rejects unsafe path %s", (path) => {
    expect(readMentionClipboard("@x", chip("@x", `[Attached: ${path}]`))).toBeNull();
  });

  it("rejects partial, mismatched, malformed and invalid chips", () => {
    const valid = chip("@Planning session", marker);
    expect(readMentionClipboard("@Planning", valid)).toBeNull();
    expect(
      readMentionClipboard(
        "@Planning session",
        valid.replace(">@Planning session<", ">@Planning<"),
      ),
    ).toBeNull();
    expect(
      readMentionClipboard("@Planning session", chip("@Planning session", `extra ${marker}`)),
    ).toBeNull();
    expect(readMentionClipboard("ordinary", "<p>ordinary</p>")).toBeNull();
  });

  it("removes synthetic inline-flex newlines but preserves block, br and text newlines", () => {
    const session = chip("@Planning session", marker);
    const file = chip("@README.md", "[Attached: README.md]");
    expect(
      readMentionClipboard(
        "Ask \n@Planning session\n to review \n@README.md",
        `<p>Ask ${session} to review ${file}</p>`,
      )?.text,
    ).toBe("Ask @Planning session to review @README.md");
    for (const html of [
      `<p>Intro</p>${session}`,
      `<p>Intro<br>${session}</p>`,
      `<p>Intro\n${session}</p>`,
    ]) {
      expect(readMentionClipboard("Intro\n@Planning session", html)?.text).toBe(
        "Intro\n@Planning session",
      );
    }
    expect(readMentionClipboard("@Planning session\nNext", `${session}<div>Next</div>`)?.text).toBe(
      "@Planning session\nNext",
    );
    expect(
      readMentionClipboard("Ask \n@Planning session\n now", `<b>Ask </b>${session}<i> now</i>`)
        ?.text,
    ).toBe("Ask @Planning session now");
  });

  it("does not rename a plain longer token when an attachment reserves it", () => {
    const session = { ...plan, title: "Plan", token: "@Plan" };
    const merged = mergeTaggedDrafts(
      { files: [], sessions: [] },
      { text: "@Plan.png @Plan", mentions: { files: [], sessions: [session] } },
      ["@Plan.png", "@Plan"],
    );
    expect(merged.text).toBe("@Plan.png @Plan (sessio)");
  });

  it("never returns live attachment files from a merge", () => {
    const first = {
      files: [],
      sessions: [plan],
      attachments: [{ token: "@file", file: new File([""], "file") }],
    };
    expect(mergeTaggedDrafts(first, { text: "text" }).mentions).toEqual({
      files: [],
      sessions: [plan],
    });
    expect(
      mergeTaggedDrafts(first, {
        text: "@a",
        mentions: { files: [{ path: "a", isDir: false }], sessions: [] },
      }).mentions,
    ).not.toHaveProperty("attachments");
  });
});
