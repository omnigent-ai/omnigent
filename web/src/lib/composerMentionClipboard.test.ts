import { describe, expect, it } from "vitest";
import { copyMentionSelection, readMentionClipboard } from "./composerMentionClipboard";
import { SESSION_MENTION_HINT, sessionMentionMarker } from "./composerMentions";
import { mentionPillMarkdown, parseMentionPillTitle } from "./mentionPills";

const first = { id: "s_first", title: "Planning", isSubagent: false };
const second = { id: "s_second", title: "Planning", isSubagent: true };

function chip(token: string, marker: string) {
  const element = document.createElement("span");
  element.setAttribute("data-omnigent-token", token);
  element.setAttribute("data-omnigent-mention", marker);
  element.textContent = token;
  return element.outerHTML;
}

describe("mention clipboard", () => {
  it("keeps old session pill titles readable and carries special titles and colon IDs", () => {
    expect(parseMentionPillTitle("omnigent-mention:session:no:scope:one")).toEqual({
      kind: "session",
      id: "scope:one",
      isSubagent: false,
    });
    const title = "Release *notes* 😁";
    const markdown = mentionPillMarkdown({
      kind: "session",
      id: "scope:one",
      title,
      isSubagent: true,
    });
    expect(parseMentionPillTitle(markdown.match(/"(omnigent-mention:[^"]+)"/)?.[1])).toEqual({
      kind: "session",
      id: "scope:one",
      isSubagent: true,
      title,
    });
    expect(
      mentionPillMarkdown({ kind: "session", id: "s_one", title: "bad\ud800", isSubagent: false }),
    ).toContain("omnigent-mention:session:no:s_one");
  });

  it("aligns multiple messages, repeated literal text, newlines and colliding titles", () => {
    const plain = "@Planning is literal\nAsk @Planning, then @Planning!";
    const html = `<p>@Planning is literal</p><p>Ask ${chip("@Planning", sessionMentionMarker(first))}, then ${chip("@Planning", sessionMentionMarker(second))}!</p>`;
    const result = readMentionClipboard(plain, html);
    expect(result?.text).toBe("@Planning is literal\nAsk @Planning, then @Planning (s_seco)!");
    expect(result?.mentions.sessions).toEqual([
      { ...first, token: "@Planning" },
      { ...second, token: "@Planning (s_seco)" },
    ]);
  });

  it("recovers file paths, folders and line ranges", () => {
    const html = `${chip("@src/", "[Attached: src/]")} ${chip("@a.ts:2-4", "[Attached file: a.ts:2-4]")}`;
    expect(readMentionClipboard("@src/ @a.ts:2-4", html)?.mentions.files).toEqual([
      { path: "src", isDir: true, token: "@src/" },
      { path: "a.ts", isDir: false, lineRange: { start: 2, end: 4 }, token: "@a.ts:2-4" },
    ]);
  });

  it("ignores partial chips, mismatched text, ordinary HTML and invalid markers", () => {
    const full = chip("@Planning", sessionMentionMarker(first));
    const partial = full.replace(">@Planning<", ">@Plann<");
    expect(readMentionClipboard("@Plann", partial)).toBeNull();
    expect(readMentionClipboard("@Other", full)).toBeNull();
    expect(readMentionClipboard("plain", "<p>plain</p>")).toBeNull();
    expect(readMentionClipboard("@Planning", chip("@Planning", SESSION_MENTION_HINT))).toBeNull();
    expect(readMentionClipboard("@tmp", chip("@tmp", "[Attached: /tmp]"))).toBeNull();
    expect(
      readMentionClipboard("@Planning", chip("@Planning", `extra ${sessionMentionMarker(first)}`)),
    ).toBeNull();
  });

  it("writes only fully selected tokens while keeping plain text readable", () => {
    const text = "Start @Planning and @file.txt end";
    const data = new Map<string, string>();
    const clipboard = {
      setData: (type: string, value: string) => data.set(type, value),
    } as unknown as DataTransfer;
    const mentions = { files: [{ path: "file.txt", isDir: false }], sessions: [first] };
    expect(copyMentionSelection(clipboard, text, 9, text.length, mentions)).toBe(true);
    expect(data.get("text/plain")).toBe("anning and @file.txt end");
    expect(data.get("text/html")).not.toContain(sessionMentionMarker(first));
    expect(
      readMentionClipboard(data.get("text/plain")!, data.get("text/html")!)?.mentions.files,
    ).toEqual([{ path: "file.txt", isDir: false, token: "@file.txt" }]);
    expect(copyMentionSelection(clipboard, text, 9, 12, mentions)).toBe(false);
  });
});
