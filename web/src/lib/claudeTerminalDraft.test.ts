import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DraftTerminal, TerminalScreen } from "./claudeTerminalDraft";
import type { SessionDraft } from "./sessionDrafts";

const RULE = "─".repeat(60);
const FOOTER = "  ⏸ manual mode on";
const CLEAR_ONE_ROW = ` ${"\x1b[107;5u".repeat(2)}${"\x1b[117;5u".repeat(2)}`;

function screen(rows: string[]): TerminalScreen {
  return { rows, typedRows: [...rows] };
}

function box(...rows: string[]): TerminalScreen {
  return screen(["● earlier reply", "", RULE, ...rows, RULE, FOOTER]);
}

class FakeTerminal implements DraftTerminal {
  current: TerminalScreen;
  pasteResult: "pasted" | "deferred" | "failed" = "pasted";
  connected = true;
  inputAt = 0;
  outputAt = 0;
  readonly pasted: string[] = [];
  readonly sent: string[] = [];
  deferredPaste: { text: string; onResult: (error: string | null) => void } | null = null;
  private readonly listeners = new Set<() => void>();

  constructor(initial: TerminalScreen) {
    this.current = initial;
  }

  readScreen(): TerminalScreen {
    return this.current;
  }

  pasteCommand(text: string, onResult: (error: string | null) => void): () => void {
    if (this.pasteResult === "failed") {
      onResult("The shell is not connected. Nothing was sent.");
      return () => {};
    }
    if (this.pasteResult === "deferred") {
      const paste = { text, onResult };
      this.deferredPaste = paste;
      return () => {
        if (this.deferredPaste === paste) this.deferredPaste = null;
      };
    }
    this.pasted.push(text);
    this.inputAt = performance.now();
    onResult(null);
    return () => {};
  }

  /** A keystroke sent from this attach, before the screen shows it. */
  type(): void {
    this.inputAt = performance.now();
  }

  lastActivity(): { inputAt: number; outputAt: number } {
    return { inputAt: this.inputAt, outputAt: this.outputAt };
  }

  sendInput(data: string): boolean {
    if (!this.connected) return false;
    this.sent.push(data);
    return true;
  }

  onScreenWrite(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  show(next: TerminalScreen): void {
    this.current = next;
    this.outputAt = performance.now();
    for (const listener of [...this.listeners]) listener();
  }
}

async function load() {
  vi.resetModules();
  const drafts = await import("./sessionDrafts");
  const handoff = await import("./claudeTerminalDraft");
  return { ...drafts, ...handoff };
}

describe("readClaudeComposer", () => {
  it("reads an empty box, a typed row and continuation rows", async () => {
    const { readClaudeComposer } = await load();
    expect(readClaudeComposer(box("❯"))).toEqual({ lines: [""] });
    expect(readClaudeComposer(box("❯ fix the bug"))).toEqual({ lines: ["fix the bug"] });
    expect(readClaudeComposer(box("❯ first", "  second"))).toEqual({
      lines: ["first", "second"],
    });
  });

  it("ignores faint hints and the queued-message hint", async () => {
    const { readClaudeComposer } = await load();
    const suggestion = screen([RULE, "❯ Try something", RULE, FOOTER]);
    suggestion.typedRows[1] = "❯              ";
    expect(readClaudeComposer(suggestion)).toEqual({ lines: [""] });
    expect(readClaudeComposer(box("❯ Press up to edit queued messages"))).toEqual({
      lines: [""],
    });
    expect(readClaudeComposer(box("❯ Quote: Press up to edit queued messages"))).toEqual({
      lines: ["Quote: Press up to edit queued messages"],
    });
  });

  it("finds the box under a titled opening rule", async () => {
    const { readClaudeComposer } = await load();
    const titled = screen([`${"─".repeat(40)} my session ─`, "❯ keep going", RULE, FOOTER]);
    expect(readClaudeComposer(titled)).toEqual({ lines: ["keep going"] });
  });

  it("declines boxes it cannot read whole", async () => {
    const { readClaudeComposer } = await load();
    expect(readClaudeComposer(box("! ls"))).toBeNull();
    expect(
      readClaudeComposer(screen([`${"─".repeat(40)} ↑ 3 more ─`, "  step 9", RULE])),
    ).toBeNull();
    expect(readClaudeComposer(screen(["❯ echoed prompt", "output"]))).toBeNull();
    expect(readClaudeComposer(screen([RULE, "❯ old", RULE, "search prompts: fix"]))).toBeNull();
    expect(readClaudeComposer(screen([RULE, "❯ ok", RULE, "❯ 1. Yes"]))).toBeNull();
  });
});

describe("composerDraftText", () => {
  it("takes one row exactly and a taller draft only when it is the moved text", async () => {
    const { composerDraftText } = await load();
    expect(composerDraftText({ lines: ["  spaced draft"] })).toBe("spaced draft");
    expect(composerDraftText({ lines: ["a long draft that", "wrapped"] })).toBeNull();
    expect(
      composerDraftText({ lines: ["a long draft that", "wrapped"] }, "a long draft that wrapped"),
    ).toBe("a long draft that wrapped");
    expect(composerDraftText({ lines: ["a full row", " wrapped"] }, "a full row wrapped")).toBe(
      "a full row wrapped",
    );
    expect(composerDraftText({ lines: ["one", "", "  three"] }, "one\n\n  three")).toBe(
      "one\n\n  three",
    );
    expect(composerDraftText({ lines: ["[Pasted text #1 +4 lines]"] })).toBeNull();
  });

  it("keeps whitespace edits made in the box", async () => {
    const { composerDraftText } = await load();
    expect(composerDraftText({ lines: ["foobar"] }, "foo bar")).toBe("foobar");
    expect(
      composerDraftText({ lines: ["a long draftthat", "wrapped"] }, "a long draft that wrapped"),
    ).toBeNull();
  });

  it("returns a collapsed paste only when it holds the moved text alone", async () => {
    const { composerDraftText, composerShows } = await load();
    const moved = "one\ntwo\nthree\nfour";
    const collapsed = { lines: ["", "[Pasted text #2 +3 lines]"] };
    expect(composerShows(collapsed, moved)).toBe(true);
    expect(composerDraftText(collapsed, moved)).toBe(moved);
    const otherPaste = { lines: ["[Pasted text #2 +5 lines]"] };
    expect(composerShows(otherPaste, moved)).toBe(false);
    expect(composerDraftText(otherPaste, moved)).toBeNull();
    const edited = { lines: ["see [Pasted text #2 +3 lines]"] };
    expect(composerShows(edited, moved)).toBe(false);
    expect(composerDraftText(edited, moved)).toBeNull();
  });
});

describe("handOffClaudeDraft", () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("moves the chat draft into an empty input box once the box shows it", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const terminal = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: "chat draft", files: [] });

    handOffClaudeDraft("s1", "terminal");

    expect(terminal.pasted).toEqual(["chat draft"]);
    expect(getSessionDraft("s1")?.text).toBe("chat draft");
    terminal.show(box("❯ chat draft"));
    expect(getSessionDraft("s1")).toBeUndefined();
  });

  it("pastes into a terminal that connects after the switch", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    setSessionDraft("s1", { text: "early draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    const terminal = new FakeTerminal(screen(["starting Claude Code"]));

    registerClaudeDraftTerminal("s1", terminal);
    expect(terminal.pasted).toEqual([]);
    terminal.show(box("❯"));
    expect(terminal.pasted).toEqual(["early draft"]);
    terminal.show(box("❯ early draft"));
    expect(getSessionDraft("s1")).toBeUndefined();
  });

  it("keeps a chat draft the input box cannot take", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const busy = new FakeTerminal(box("❯ terminal's own draft"));
    registerClaudeDraftTerminal("s1", busy);
    setSessionDraft("s1", { text: "chat draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    expect(busy.pasted).toEqual([]);

    const empty = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s2", empty);
    registerClaudeDraftTerminal("s3", empty);
    const file = new File(["data"], "notes.txt");
    setSessionDraft("s2", { text: "see attached", files: [file] });
    handOffClaudeDraft("s2", "terminal");
    setSessionDraft("s3", { text: "!ls", files: [] });
    handOffClaudeDraft("s3", "terminal");

    expect(empty.pasted).toEqual([]);
    expect(getSessionDraft("s1")?.text).toBe("chat draft");
    expect(getSessionDraft("s2")?.files).toEqual([file]);
    expect(getSessionDraft("s3")?.text).toBe("!ls");
  });

  it("keeps chat drafts with tagged mentions or review comments", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const empty = new FakeTerminal(box("❯"));
    const tagged: SessionDraft = {
      text: "ask @Alpha",
      files: [],
      mentions: {
        files: [],
        sessions: [{ id: "s_alpha", title: "Alpha", isSubagent: false, token: "@Alpha" }],
      },
    };
    const reviewed: SessionDraft = {
      text: "see the comment",
      files: [],
      reviewComments: [{ id: "review" } as NonNullable<SessionDraft["reviewComments"]>[number]],
    };
    for (const [sessionId, draft] of [
      ["s1", tagged],
      ["s2", reviewed],
    ] as const) {
      registerClaudeDraftTerminal(sessionId, empty);
      setSessionDraft(sessionId, draft);
      handOffClaudeDraft(sessionId, "terminal");
    }

    expect(empty.pasted).toEqual([]);
    expect(getSessionDraft("s1")?.mentions).toEqual(tagged.mentions);
    expect(getSessionDraft("s2")?.reviewComments).toEqual(reviewed.reviewComments);
  });

  it("pastes once when another attach registers before the paste shows", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const first = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", first);
    setSessionDraft("s1", { text: "chat draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    const second = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", second);
    second.show(box("❯"));

    first.show(box("❯ chat draft"));

    expect([...first.pasted, ...second.pasted]).toEqual(["chat draft"]);
    expect(getSessionDraft("s1")).toBeUndefined();
  });

  it("moves a waiting paste to the attach that remains when its own is released", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const older = new FakeTerminal(box("❯"));
    const newer = new FakeTerminal(box("❯"));
    newer.pasteResult = "deferred";
    registerClaudeDraftTerminal("s1", older);
    const releaseNewer = registerClaudeDraftTerminal("s1", newer);
    setSessionDraft("s1", { text: "chat draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    expect(newer.deferredPaste?.text).toBe("chat draft");

    releaseNewer();

    expect(newer.deferredPaste).toBeNull();
    expect(older.pasted).toEqual(["chat draft"]);
    older.show(box("❯ chat draft"));
    expect(getSessionDraft("s1")).toBeUndefined();
  });

  it("resumes a confirmed paste on a reconnected attach without pasting again", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const terminal = new FakeTerminal(box("❯"));
    const release = registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: "chat draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    release();

    const reconnected = new FakeTerminal(box("❯ chat draft"));
    registerClaudeDraftTerminal("s1", reconnected);

    expect(terminal.pasted).toEqual(["chat draft"]);
    expect(reconnected.pasted).toEqual([]);
    expect(getSessionDraft("s1")).toBeUndefined();
  });

  it("keeps the chat draft when the paste fails or never shows", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const failing = new FakeTerminal(box("❯"));
    failing.pasteResult = "failed";
    registerClaudeDraftTerminal("s1", failing);
    setSessionDraft("s1", { text: "failed draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    failing.show(box("❯"));
    expect(getSessionDraft("s1")?.text).toBe("failed draft");

    vi.useFakeTimers();
    const stuck = new FakeTerminal(box("❯"));
    stuck.pasteResult = "deferred";
    registerClaudeDraftTerminal("s2", stuck);
    setSessionDraft("s2", { text: "stuck draft", files: [] });
    handOffClaudeDraft("s2", "terminal");
    vi.advanceTimersByTime(30_000);

    expect(stuck.deferredPaste).toBeNull();
    stuck.show(box("❯"));
    expect(stuck.pasted).toEqual([]);
    expect(getSessionDraft("s2")?.text).toBe("stuck draft");
  });

  it("keeps the box draft when the clear cannot be sent", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const terminal = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: "a long draft that wrapped", files: [] });
    handOffClaudeDraft("s1", "terminal");
    terminal.show(box("❯ a long draft that", "  wrapped"));
    terminal.connected = false;

    handOffClaudeDraft("s1", "chat");
    expect(getSessionDraft("s1")).toBeUndefined();

    terminal.connected = true;
    handOffClaudeDraft("s1", "chat");
    expect(getSessionDraft("s1")?.text).toBe("a long draft that wrapped");
  });

  it("returns a multi-line draft the box collapsed", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const moved = "one\ntwo\nthree\nfour";
    const terminal = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: moved, files: [] });
    handOffClaudeDraft("s1", "terminal");
    terminal.show(box("❯", "  [Pasted text #1 +3 lines]"));
    expect(getSessionDraft("s1")).toBeUndefined();

    handOffClaudeDraft("s1", "chat");

    expect(getSessionDraft("s1")?.text).toBe(moved);
    expect(terminal.sent).toHaveLength(1);
  });

  it("stops trusting a moved draft once the box sends, replaces or stops watching it", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const moved = "one\ntwo\nthree\nfour";
    const terminal = new FakeTerminal(box("❯"));
    const release = registerClaudeDraftTerminal("s1", terminal);
    const moveIn = (placeholder: string) => {
      setSessionDraft("s1", { text: moved, files: [] });
      terminal.show(box("❯"));
      handOffClaudeDraft("s1", "terminal");
      terminal.show(box(`❯ ${placeholder}`));
    };

    moveIn("[Pasted text #1 +3 lines]");
    terminal.show(box("❯"));
    terminal.show(box("❯ [Pasted text #1 +3 lines]"));
    handOffClaudeDraft("s1", "chat");
    moveIn("[Pasted text #2 +3 lines]");
    terminal.show(box("❯ [Pasted text #3 +3 lines]"));
    handOffClaudeDraft("s1", "chat");
    expect(getSessionDraft("s1")).toBeUndefined();
    expect(terminal.sent).toEqual([]);

    moveIn("[Pasted text #4 +3 lines]");
    release();
    const reconnected = new FakeTerminal(box("❯ [Pasted text #4 +3 lines]"));
    registerClaudeDraftTerminal("s1", reconnected);
    handOffClaudeDraft("s1", "chat");
    expect(getSessionDraft("s1")).toBeUndefined();
    expect(reconnected.sent).toEqual([]);
  });

  it("keeps the chat draft and empties the box when Chat returns before the paste shows", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const terminal = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: "chat draft", files: [] });
    handOffClaudeDraft("s1", "terminal");
    handOffClaudeDraft("s1", "chat");

    terminal.show(box("❯ chat draft"));
    expect(terminal.sent).toEqual([CLEAR_ONE_ROW]);
    expect(getSessionDraft("s1")?.text).toBe("chat draft");

    const returning = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s2", returning);
    setSessionDraft("s2", { text: "second draft", files: [] });
    handOffClaudeDraft("s2", "terminal");
    handOffClaudeDraft("s2", "chat");
    handOffClaudeDraft("s2", "terminal");
    returning.show(box("❯ second draft"));
    expect(returning.pasted).toEqual(["second draft"]);
    expect(returning.sent).toEqual([]);
    expect(getSessionDraft("s2")).toBeUndefined();
  });

  it("moves the input box draft into Chat and empties the box", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal } = await load();
    const terminal = new FakeTerminal(box("❯ terminal draft"));
    registerClaudeDraftTerminal("s1", terminal);

    handOffClaudeDraft("s1", "chat");

    expect(terminal.sent).toEqual([CLEAR_ONE_ROW]);
    expect(getSessionDraft("s1")?.text).toBe("terminal draft");
  });

  it("leaves the box alone while a keystroke may not be on screen yet", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal } = await load();
    let now = 10_000;
    vi.spyOn(performance, "now").mockImplementation(() => now);
    const other = new FakeTerminal(box("❯ draft"));
    const terminal = new FakeTerminal(box("❯ draft"));
    registerClaudeDraftTerminal("s1", other);
    registerClaudeDraftTerminal("s1", terminal);

    terminal.type();
    now += 100;
    terminal.show(box("❯ draft"));
    handOffClaudeDraft("s1", "chat");
    other.type();
    now += 5_000;
    handOffClaudeDraft("s1", "chat");
    expect(terminal.sent).toEqual([]);
    expect(getSessionDraft("s1")).toBeUndefined();

    for (const attach of [other, terminal]) attach.show(box("❯ draft and more"));
    handOffClaudeDraft("s1", "chat");
    expect(terminal.sent).toEqual([CLEAR_ONE_ROW]);
    expect(getSessionDraft("s1")?.text).toBe("draft and more");
  });

  it("leaves both drafts alone when Chat already holds its own", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const terminal = new FakeTerminal(box("❯ terminal draft"));
    registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: "chat draft", files: [] });

    handOffClaudeDraft("s1", "chat");

    expect(terminal.sent).toEqual([]);
    expect(getSessionDraft("s1")?.text).toBe("chat draft");
  });

  it("returns a moved draft verbatim after the box wraps it", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal, setSessionDraft } =
      await load();
    const terminal = new FakeTerminal(box("❯"));
    registerClaudeDraftTerminal("s1", terminal);
    setSessionDraft("s1", { text: "a long draft that wrapped", files: [] });
    handOffClaudeDraft("s1", "terminal");
    terminal.show(box("❯ a long draft that", "  wrapped"));
    expect(getSessionDraft("s1")).toBeUndefined();

    handOffClaudeDraft("s1", "chat");

    expect(getSessionDraft("s1")?.text).toBe("a long draft that wrapped");
    expect(terminal.sent).toHaveLength(1);
  });

  it("does nothing once the terminal is released", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal } = await load();
    const terminal = new FakeTerminal(box("❯ terminal draft"));
    registerClaudeDraftTerminal("s1", terminal)();

    handOffClaudeDraft("s1", "chat");

    expect(terminal.sent).toEqual([]);
    expect(getSessionDraft("s1")).toBeUndefined();
  });
});
