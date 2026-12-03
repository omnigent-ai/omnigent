import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  copyMentionSelection,
  readMentionClipboard as readClipboard,
} from "./composerMentionClipboard";
import {
  copiedMentionMarkers,
  rememberCopiedMentionMarkers,
  resetCopiedMentionMarkersForTests,
} from "./copiedMentionMarkers";
import { mergeTaggedDrafts, sessionMentionMarker } from "./composerMentions";
import { mentionPillMarkdown, parseMentionPillTitle } from "./mentionPills";

const plan = { id: "session_one", title: "Planning session", isSubagent: false };
const marker = sessionMentionMarker(plan);

const readMentionClipboard = (text: string, html: string) =>
  readClipboard(text, html, copiedMentionMarkers());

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
  beforeEach(() => {
    localStorage.clear();
    resetCopiedMentionMarkersForTests();
  });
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
    expect(copiedMentionMarkers().has(sessionMentionMarker({ ...plan, title: "Plan" }))).toBe(true);
    expect(copiedMentionMarkers().has("[Attached: docs/a.ts]")).toBe(false);
    expect(copyMentionSelection(transfer, text, 0, text.length, mentions)).toBe(true);
    expect(copiedMentionMarkers().has("[Attached: docs/a.ts]")).toBe(true);
    const recovered = readMentionClipboard(data.get("text/plain")!, data.get("text/html")!);
    expect(recovered?.mentions.sessions[0]?.id).toBe(plan.id);
    expect(recovered?.mentions.files[0]?.path).toBe("docs/a.ts");
  });

  it("aligns whitespace across messages and resolves collisions", () => {
    const other = { ...plan, id: "other_id", isSubagent: true };
    rememberCopiedMentionMarkers([marker, sessionMentionMarker(other)]);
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

  it("requires copied markers for sessions and files", () => {
    const token = "@Planning session";
    const session = chip(token, marker);
    const fileMarker = "[Attached: file.txt]";
    const file = chip("@file.txt", fileMarker);
    expect(readMentionClipboard(token, session)).toBeNull();
    expect(readMentionClipboard("@file.txt", file)).toBeNull();
    rememberCopiedMentionMarkers([fileMarker]);
    const mixed = readMentionClipboard(`${token} @file.txt`, `${session} ${file}`);
    expect(mixed?.text).toBe(`${token} @file.txt`);
    expect(mixed?.mentions.sessions).toEqual([]);
    expect(mixed?.mentions.files[0]?.path).toBe("file.txt");
    rememberCopiedMentionMarkers([marker]);
    expect(readMentionClipboard(token, session)?.mentions.sessions[0]?.id).toBe(plan.id);
  });

  it("recovers folders and ranges and derives labels from markers", () => {
    rememberCopiedMentionMarkers([marker, "[Attached: src/]", "[Attached file: src/a.ts:3-9]"]);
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
    rememberCopiedMentionMarkers([`[Attached: ${path}]`]);
    expect(readMentionClipboard("@x", chip("@x", `[Attached: ${path}]`))).toBeNull();
  });

  it("rejects partial, mismatched, malformed and invalid chips", () => {
    rememberCopiedMentionMarkers([marker, `extra ${marker}`]);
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
    rememberCopiedMentionMarkers([marker, "[Attached: README.md]"]);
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
  it("shares the last 50 deduplicated markers through storage", () => {
    const markers = Array.from(
      { length: 52 },
      (_, index) => `[Session: "Title" id=s_${index} subagent=no]`,
    );
    rememberCopiedMentionMarkers(markers);
    rememberCopiedMentionMarkers([markers[2]!]);
    resetCopiedMentionMarkersForTests();
    const saved = [...copiedMentionMarkers()];
    expect(saved).toHaveLength(50);
    expect(saved).not.toContain(markers[0]);
    expect(saved[saved.length - 1]).toBe(markers[2]);
  });

  it.each(["invalid-json", "{}"])("recovers storage after malformed history", (badValue) => {
    localStorage.setItem("omnigent:copied-mention-markers", badValue);
    expect(copiedMentionMarkers().size).toBe(0);
    rememberCopiedMentionMarkers([marker]);
    resetCopiedMentionMarkersForTests();
    expect(copiedMentionMarkers().has(marker)).toBe(true);
  });

  it("retains copied markers in memory when storage fails", () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    try {
      rememberCopiedMentionMarkers([marker]);
      expect(copiedMentionMarkers().has(marker)).toBe(true);
    } finally {
      setItem.mockRestore();
    }
  });
});
