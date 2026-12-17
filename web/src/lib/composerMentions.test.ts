// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  detectMentionAt,
  recallFileMentions,
  recallSessionMentions,
  composerInlineMentions,
  expandMentionTokens,
  findMentionTokens,
  harnessSupportsFileMentions,
  mentionTokenAtCaret,
  newFileMentionToken,
  presentMentions,
  presentTaggedMentions,
  rankSessionMentions,
  readableSentText,
  replaceSentMentions,
  separateMentionEdges,
  resolveMentionHarness,
  SESSION_MENTION_HINT,
  sessionMentionMarker,
  sessionMentionToken,
  withSessionMentionHint,
  type SessionMention,
} from "@/lib/composerMentions";

const alpha: SessionMention = { id: "s_alpha", title: "Alpha planning", isSubagent: false };
const child: SessionMention = { id: "s_child", title: "auth", isSubagent: true };

describe("findMentionTokens", () => {
  it("finds tokens at word boundaries, longest first, in text order", () => {
    const text = "see @a.ts:3-9 and @a.ts, not x@a.ts or @a.tsx";
    expect(findMentionTokens(text, ["@a.ts", "@a.ts:3-9"])).toEqual([
      { start: 4, end: 13, token: "@a.ts:3-9" },
      { start: 18, end: 23, token: "@a.ts" },
    ]);
  });

  it("matches multi-word session tokens", () => {
    expect(findMentionTokens("ask @Alpha planning now", ["@Alpha planning"])).toEqual([
      { start: 4, end: 19, token: "@Alpha planning" },
    ]);
  });
});

describe("mentionTokenAtCaret", () => {
  it("returns the token the caret ends or sits inside", () => {
    const text = "ask @Alpha planning now";
    expect(mentionTokenAtCaret(text, 19, ["@Alpha planning"])?.start).toBe(4);
    expect(mentionTokenAtCaret(text, 10, ["@Alpha planning"])?.start).toBe(4);
    expect(mentionTokenAtCaret(text, 4, ["@Alpha planning"])).toBeNull();
    expect(mentionTokenAtCaret(text, 20, ["@Alpha planning"])).toBeNull();
  });
});

describe("separateMentionEdges", () => {
  const tokens = ["@readme.md", "@Alpha planning"];
  // Inserts ``text`` at ``at`` (a collapsed caret) in ``value``.
  const typeAt = (value: string, at: number, text: string) =>
    separateMentionEdges(value, { start: at, end: at, text }, tokens);

  it("adds a space when text is typed right after a token, keeping the neighbour's identity", () => {
    expect(typeAt("Read @readme.md", 15, "x")).toEqual({ text: " x", caret: 2 });
    expect(typeAt("@Alpha planning", 15, "x")).toEqual({ text: " x", caret: 2 });
    const value = "Read @readme.md more";
    const adjusted = typeAt(value, 15, "x");
    const next = value.slice(0, 15) + adjusted!.text + value.slice(15);
    expect(findMentionTokens(next, tokens)).toEqual([{ start: 5, end: 15, token: "@readme.md" }]);
  });

  it("adds a space when text is typed right before a token, keeping the caret after the text", () => {
    expect(typeAt("Read @readme.md", 5, "x")).toEqual({ text: "x ", caret: 1 });
  });

  it("adds both spaces when text replaces the gap between two tokens", () => {
    expect(
      separateMentionEdges("@readme.md @Alpha planning", { start: 10, end: 11, text: "x" }, tokens),
    ).toEqual({ text: " x ", caret: 2 });
  });

  it("leaves punctuation that a token may end with, and whitespace, untouched", () => {
    expect(typeAt("Read @readme.md", 15, ",")).toBeNull();
    expect(typeAt("Read @readme.md", 15, " ")).toBeNull();
    expect(typeAt("Read @readme.md", 15, "\n")).toBeNull();
    expect(typeAt("Read @readme.md", 5, " ")).toBeNull();
  });

  it("adds a space for punctuation a token may not end with", () => {
    expect(typeAt("Read @readme.md", 15, "(")).toEqual({ text: " (", caret: 2 });
    expect(typeAt("Read @readme.md", 5, "(")).toEqual({ text: "( ", caret: 1 });
  });

  it("works in the middle of text, next to a token that has words on both sides", () => {
    expect(typeAt("Read @readme.md more", 15, "x")).toEqual({ text: " x", caret: 2 });
    expect(typeAt("see the @readme.md file", 8, "x")).toEqual({ text: "x ", caret: 1 });
  });

  it("checks each end of a multi-character paste on its own", () => {
    expect(typeAt("Read @readme.md", 15, "foo bar")).toEqual({ text: " foo bar", caret: 8 });
    expect(typeAt("Read @readme.md", 5, "foo bar")).toEqual({ text: "foo bar ", caret: 7 });
    expect(typeAt("Read @readme.md", 15, "foo ")).toEqual({ text: " foo ", caret: 5 });
    expect(typeAt("Read @readme.md", 5, "foo ")).toBeNull();
  });

  it("adds no space when a longer tag would take over the neighbouring tag's match", () => {
    // Typing after the first @Alpha would make "@Alpha x" match in place of "@Alpha".
    expect(
      separateMentionEdges("@Alpha and @Alpha x", { start: 6, end: 6, text: "x" }, [
        "@Alpha",
        "@Alpha x",
      ]),
    ).toBeNull();
  });

  it("leaves an insert that replaces the token itself alone", () => {
    expect(
      separateMentionEdges("Read @readme.md", { start: 5, end: 15, text: "x" }, tokens),
    ).toBeNull();
  });

  it("does nothing without tokens or with a deletion", () => {
    expect(typeAt("Read plain text", 15, "x")).toBeNull();
    expect(
      separateMentionEdges("Read @readme.md", { start: 15, end: 15, text: "" }, tokens),
    ).toBeNull();
    expect(
      separateMentionEdges("Read @readme.md", { start: 15, end: 15, text: "x" }, []),
    ).toBeNull();
  });
});

describe("unique tokens across files and sessions", () => {
  const readmeSession: SessionMention = { id: "s_readme1", title: "README.md", isSubagent: false };
  const readmeFile = { path: "README.md", isDir: false };
  const targets = (text: string, mentions: ReturnType<typeof composerInlineMentions>) =>
    [...expandMentionTokens(text, mentions).matchAll(/id=(\w+)|Attached: ([^\]]+)/g)].map(
      (m) => m[1] ?? `file:${m[2]}`,
    );

  it("suffixes the file when a session already owns the plain token", () => {
    const sessionToken = sessionMentionToken(readmeSession, []);
    const fileToken = newFileMentionToken(readmeFile, [sessionToken]);
    expect([sessionToken, fileToken]).toEqual(["@README.md", "@README.md (file)"]);
    const mentions = composerInlineMentions(
      {
        files: [{ ...readmeFile, token: fileToken }],
        sessions: [{ ...readmeSession, token: sessionToken }],
      },
      null,
    );
    expect(targets(`compare ${sessionToken} with ${fileToken}`, mentions)).toEqual([
      "s_readme1",
      "file:README.md",
    ]);
  });

  it("suffixes the session when a file already owns the plain token", () => {
    const fileToken = newFileMentionToken(readmeFile, []);
    const sessionToken = sessionMentionToken(readmeSession, [fileToken]);
    expect([fileToken, sessionToken]).toEqual(["@README.md", "@README.md (s_read)"]);
    const mentions = composerInlineMentions(
      {
        files: [{ ...readmeFile, token: fileToken }],
        sessions: [{ ...readmeSession, token: sessionToken }],
      },
      null,
    );
    expect(targets(`compare ${fileToken} with ${sessionToken}`, mentions)).toEqual([
      "file:README.md",
      "s_readme1",
    ]);
  });

  it("keeps same-title sessions apart even when their ids share a prefix", () => {
    const sessions = ["abcdef111111a", "abcdef222222b", "abcdef111111c"].map((id) => ({
      id,
      title: "Fix",
      isSubagent: false,
    }));
    const taken: string[] = [];
    const tagged = sessions.map((session) => {
      const token = sessionMentionToken(session, taken);
      taken.push(token);
      return { ...session, token };
    });
    expect(taken).toEqual(["@Fix", "@Fix (abcdef)", "@Fix (abcdef111111)"]);
    const mentions = composerInlineMentions({ files: [], sessions: tagged }, null);
    expect(targets(taken.join(" and "), mentions)).toEqual(sessions.map((s) => s.id));
  });
});

describe("pasted chips in the token scan", () => {
  it("keeps a pasted chip whole when a session token is a prefix of its name", () => {
    const file = new File(["p"], "Plan.png", { type: "image/png" });
    const tags = {
      files: [],
      sessions: [{ id: "s_plan", title: "Plan", isSubagent: false, token: "@Plan" }],
      attachments: [{ token: "@Plan.png", file }],
    };
    const mentions = composerInlineMentions(tags, null);
    expect(expandMentionTokens("Ask @Plan @Plan.png", mentions)).toBe(
      'Ask [Session: "Plan" id=s_plan subagent=no] @Plan.png',
    );
  });
});

describe("expanding composer text", () => {
  const mentions = composerInlineMentions(
    {
      files: [{ path: "src/a.ts", isDir: false }],
      sessions: [
        { ...child, token: "@auth" },
        { ...alpha, token: "@Alpha planning" },
      ],
    },
    "codex-native",
  );

  it("replaces each token with its marker where it sits", () => {
    expect(
      expandMentionTokens("Ask @auth to diff @src/a.ts against @Alpha planning.", mentions),
    ).toBe(
      'Ask [Session: "auth" id=s_child subagent=yes] to diff [Attached file: src/a.ts] ' +
        'against [Session: "Alpha planning" id=s_alpha subagent=no].',
    );
  });

  it("does not count a token found only inside a longer token as present", () => {
    const clashing = [
      { token: "@README.md", marker: "[Session: …]" },
      { token: "@README.md (file)", marker: "[Attached: README.md]" },
    ];
    expect(presentMentions(clashing, ["see @README.md (file)"]).map((m) => m.token)).toEqual([
      "@README.md (file)",
    ]);
  });

  it("drops mentions whose token was deleted from every segment", () => {
    expect(presentMentions(mentions, ["only @auth here"]).map((m) => m.token)).toEqual(["@auth"]);
  });

  it("keeps only the tagged files and sessions whose token is still present", () => {
    const tagged = {
      files: [{ path: "src/app.ts", isDir: false, token: "@src/app.ts" }],
      sessions: [{ ...alpha, token: "@Alpha planning" }],
    };
    expect(presentTaggedMentions(tagged, ["check @Alpha planning"])).toEqual({
      files: [],
      sessions: [{ ...alpha, token: "@Alpha planning" }],
    });
    expect(presentTaggedMentions(tagged, ["nothing tagged"])).toBeUndefined();
    expect(presentTaggedMentions(undefined, ["@src/app.ts"])).toBeUndefined();
  });

  it("appends the hint once, only when a session is tagged", () => {
    expect(withSessionMentionHint("go ", true)).toBe(`go\n\n${SESSION_MENTION_HINT}`);
    expect(withSessionMentionHint("go", false)).toBe("go");
    // A restored message that already carries the hint keeps one copy.
    const restored = withSessionMentionHint("go", true);
    expect(withSessionMentionHint(`${restored} and more`, true)).toBe(
      `${restored} and more\n\n${SESSION_MENTION_HINT}`,
    );
    expect(withSessionMentionHint(restored, true)).toBe(restored);
  });
});

describe("reading a sent message", () => {
  const sent =
    `Ask ${sessionMentionMarker(child)} about [Attached: src/a.ts]\n` +
    `[Attached: /tmp/upload.png]\n\nthanks\n\n${SESSION_MENTION_HINT}`;

  it("neutralizes title characters that would break the marker", () => {
    expect(sessionMentionMarker({ id: "s_1", title: 'Fix "CI" [x]\nnow', isSubagent: false })).toBe(
      '[Session: "Fix CI x now" id=s_1 subagent=no]',
    );
  });

  it("turns markers into @names, drops uploads and the hint", () => {
    expect(readableSentText(sent)).toBe("Ask @auth about @src/a.ts\nthanks");
  });

  it("stays linear on malformed markers", () => {
    // Each input took seconds with patterns that rescan after an unclosed "[";
    // the test's default timeout is the guard, not a timing assertion.
    const inputs = [
      `${" ".repeat(200_000)}x`,
      "[Attached:".repeat(50_000),
      `[Attached:${" ".repeat(200_000)}`,
      `${"[Tagged sessions:".repeat(20_000)}x`,
      `[Session: "${"a".repeat(200_000)}`,
    ];
    for (const input of inputs) expect(readableSentText(input)).toBe(input);
  });

  it("keeps a session marker the user typed as text when there is no hint", () => {
    const typed = 'why is [Session: "x" id=y subagent=no] inline?';
    expect(readableSentText(typed)).toBe(typed);
    const seen: string[] = [];
    replaceSentMentions(typed, (m) => {
      seen.push(m.kind);
      return "";
    });
    expect(seen).toEqual([]);
  });

  it("keeps hint-looking text the user typed mid-message", () => {
    const typed = "why does [Tagged sessions: read] show up?";
    expect(readableSentText(typed)).toBe(typed);
  });

  it("hands each mention to the renderer", () => {
    const seen: string[] = [];
    replaceSentMentions(sent, (m) => {
      seen.push(m.kind === "session" ? `${m.id}:${m.isSubagent}` : m.path);
      return "";
    });
    expect(seen).toEqual(["s_child:true", "src/a.ts"]);
  });
});

describe("rankSessionMentions", () => {
  it("filters by title case-insensitively, keeps order, dedupes and caps", () => {
    const beta: SessionMention = { id: "s_beta", title: "Beta ALPHA", isSubagent: false };
    expect(rankSessionMentions([alpha, child, beta, alpha], "alpha")).toEqual([alpha, beta]);
    expect(rankSessionMentions([alpha, child, beta], "", 2)).toEqual([alpha, child]);
  });

  it("matches nothing for a path-shaped query", () => {
    expect(rankSessionMentions([alpha], "src/")).toEqual([]);
  });
});

describe("detectMentionAt", () => {
  it("continues across a space only while a listed session title still matches", () => {
    const titles = ["Casual greeting", "Explain Omnigent Repo"];
    expect(detectMentionAt("hi @casual g", 12, titles)).toEqual({
      query: "casual g",
      start: 3,
      end: 12,
    });
    expect(detectMentionAt("@casual ", 8, titles)?.query).toBe("casual ");
    // No listed title contains the query, so the space finishes the token.
    expect(detectMentionAt("@casual x", 9, titles)).toBeNull();
    // A double space or a newline always finishes it.
    expect(detectMentionAt("@casual  ", 9, titles)).toBeNull();
    expect(detectMentionAt("@casual\ng", 9, titles)).toBeNull();
  });
});

describe("recallFileMentions", () => {
  it("turns relative file markers back into tokens and tags", () => {
    expect(
      recallFileMentions(
        "check [Attached: src/app.ts] and [Attached file: docs/] lines [Attached: a.ts:3-9]",
      ),
    ).toEqual({
      text: "check @src/app.ts and @docs/ lines @a.ts:3-9",
      files: [
        { path: "src/app.ts", isDir: false },
        { path: "docs", isDir: true },
        { path: "a.ts", isDir: false, lineRange: { start: 3, end: 9 } },
      ],
    });
  });

  it("gives a file a token no recalled session uses", () => {
    expect(recallFileMentions("see [Attached: README.md]", ["@README.md"])).toEqual({
      text: "see @README.md (file)",
      files: [{ path: "README.md", isDir: false, token: "@README.md (file)" }],
    });
  });

  it("drops upload markers and leaves session markers alone", () => {
    const session = '[Session: "Fix CI" id=sess_1 subagent=no]';
    expect(recallFileMentions(`[Attached: /tmp/up.png]see ${session}`)).toEqual({
      text: `see ${session}`,
      files: [],
    });
  });
});

describe("recallSessionMentions", () => {
  const plan = (id: string) => `[Session: "Plan" id=${id} subagent=no]`;

  it("turns tagged markers back into unique tokens and drops the hint", () => {
    const recalled = recallSessionMentions(
      `compare ${plan("s_aaaaaaaa")} with ${plan("s_bbbbbbbb")} and ${plan("s_aaaaaaaa")}\n\n` +
        SESSION_MENTION_HINT,
      [`see ${plan("s_bbbbbbbb")}`],
    );
    expect(recalled.sessions.map((s) => [s.id, s.token])).toEqual([
      ["s_aaaaaaaa", "@Plan"],
      ["s_bbbbbbbb", "@Plan (s_bbbb)"],
    ]);
    expect(recalled.main).toBe("compare @Plan with @Plan (s_bbbb) and @Plan");
    expect(recalled.others).toEqual(["see @Plan (s_bbbb)"]);
  });

  it("leaves markers the user typed alone when there is no trailing hint", () => {
    const text = `why does ${plan("s_x")} look like this?`;
    expect(recallSessionMentions(text)).toEqual({ main: text, others: [], sessions: [] });
  });
});

describe("harnessSupportsFileMentions", () => {
  const declared = new Set(["claude-sdk"]);

  it("covers native harnesses through the agent registry", () => {
    expect(harnessSupportsFileMentions("claude-native", new Set())).toBe(true);
    expect(harnessSupportsFileMentions("native-pi", new Set())).toBe(true);
  });

  it("covers other harnesses only when the server declares them", () => {
    expect(harnessSupportsFileMentions("claude-sdk", declared)).toBe(true);
    expect(harnessSupportsFileMentions("claude-sdk", new Set())).toBe(false);
    expect(harnessSupportsFileMentions("openai-agents", declared)).toBe(false);
  });

  it("prefers per-host workspace_file_mentions over server declarations", () => {
    const serverWithAcp = new Set(["acp:demo"]);
    expect(harnessSupportsFileMentions("acp:demo", new Set(), { "acp:demo": true })).toBe(true);
    expect(harnessSupportsFileMentions("acp:demo", serverWithAcp, { "acp:demo": false })).toBe(
      false,
    );
    expect(harnessSupportsFileMentions("acp:demo", serverWithAcp, {})).toBe(false);
    expect(harnessSupportsFileMentions("acp:demo", serverWithAcp)).toBe(false);
    expect(harnessSupportsFileMentions("claude-sdk", declared, { "claude-sdk": false })).toBe(true);
    expect(
      harnessSupportsFileMentions("claude-native", new Set(), { "claude-native": false }),
    ).toBe(true);
  });

  it("is false before the session's harness is known", () => {
    expect(harnessSupportsFileMentions(null, declared)).toBe(false);
  });
});

describe("resolveMentionHarness", () => {
  it("recovers acp:<slug> from the bound agent when the session snapshot canonicalized to acp", () => {
    expect(resolveMentionHarness("acp", "acp:demo")).toBe("acp:demo");
    expect(resolveMentionHarness(null, "acp:demo")).toBe("acp:demo");
  });

  it("preserves explicit session harnesses and falls back cleanly without a slug", () => {
    expect(resolveMentionHarness("codex-native", "acp:demo")).toBe("codex-native");
    expect(resolveMentionHarness("acp", null)).toBe("acp");
    expect(resolveMentionHarness("acp", "claude-sdk")).toBe("acp");
  });
});
