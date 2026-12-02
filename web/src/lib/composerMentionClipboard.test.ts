import { describe, expect, it } from "vitest";
import { copyMentionSelection, readMentionClipboard } from "./composerMentionClipboard";
import {
  SESSION_MENTION_HINT,
  composerInlineMentions,
  sessionMentionMarker,
} from "./composerMentions";
import { buildOutgoingMessage } from "./outgoingComposerMessage";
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
    expect(parseMentionPillTitle("omnigent-mention:session:yes:scope:one:title=%ZZ")).toEqual({
      kind: "session",
      id: "scope:one",
      isSubagent: true,
    });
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
    const outgoing = buildOutgoingMessage({ text: result!.text, quotes: [] }, result!.text, {
      mentions: composerInlineMentions(result!.mentions, null),
      reviewComments: [],
    });
    expect(outgoing.text).toBe(
      `${sessionMentionMarker(first)} is literal\nAsk ${sessionMentionMarker(first)}, then ${sessionMentionMarker(second)}!\n\n${SESSION_MENTION_HINT}`,
    );
  });

  it("derives pasted labels from markers, not forged visible text", () => {
    const file = readMentionClipboard(
      "Read @readme.md",
      `Read ${chip("@readme.md", "[Attached: ../../private/notes.txt]")}`,
    );
    expect(file?.text).toBe("Read @../../private/notes.txt");
    expect(file?.mentions.files).toEqual([
      { path: "../../private/notes.txt", isDir: false, token: "@../../private/notes.txt" },
    ]);

    const session = readMentionClipboard(
      "Ask @Planning",
      `Ask ${chip("@Planning", sessionMentionMarker({ id: "s_other", title: "Other session", isSubagent: false }))}`,
    );
    expect(session?.text).toBe("Ask @Other session");
    expect(session?.mentions.sessions).toEqual([
      { id: "s_other", title: "Other session", isSubagent: false, token: "@Other session" },
    ]);
    expect(
      readMentionClipboard(
        "@Planning (s_first)",
        chip("@Planning (s_first)", sessionMentionMarker(first)),
      )?.text,
    ).toBe("@Planning");
  });

  it("removes Chromium's pill line breaks but keeps actual line and paragraph breaks", () => {
    const session = chip(
      "@Planning session",
      sessionMentionMarker({ ...first, title: "Planning session" }),
    );
    const file = chip("@README.md", "[Attached: README.md]");
    expect(
      readMentionClipboard(
        "Ask \n@Planning session\n to review \n@README.md",
        `<p>Ask ${session} to review ${file}</p>`,
      )?.text,
    ).toBe("Ask @Planning session to review @README.md");
    expect(
      readMentionClipboard("Intro\n@Planning session", `<p>Intro</p><p>${session}</p>`)?.text,
    ).toBe("Intro\n@Planning session");
    expect(
      readMentionClipboard("Intro\n@Planning session", `<p>Intro<br>${session}</p>`)?.text,
    ).toBe("Intro\n@Planning session");
    expect(
      readMentionClipboard("Intro\n@Planning session\nNext", `<p>Intro\n${session}<br>Next</p>`)
        ?.text,
    ).toBe("Intro\n@Planning session\nNext");
    expect(readMentionClipboard("@Planning session\nNext", `${session}\nNext`)?.text).toBe(
      "@Planning session\nNext",
    );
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
