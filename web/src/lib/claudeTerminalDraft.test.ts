import { beforeEach, describe, expect, it, vi } from "vitest";
import type { DraftTerminal, TerminalScreen } from "./claudeTerminalDraft";

const RULE = "─".repeat(60);
const FOOTER = "  ⏸ manual mode on";
const CLEAR_ONE_ROW = ` ${"\x1b[107;5u".repeat(2)}${"\x1b[117;5u".repeat(2)}`;

function screen(rows: string[], dimRows: number[] = []): TerminalScreen {
  return {
    rows,
    typedRows: rows.map((row, index) => (dimRows.includes(index) ? " ".repeat(row.length) : row)),
  };
}

function box(...rows: string[]): TerminalScreen {
  return screen(["● earlier reply", "", RULE, ...rows, RULE, FOOTER]);
}

class FakeTerminal implements DraftTerminal {
  current: TerminalScreen;
  readonly pasted: string[] = [];
  readonly sent: string[] = [];
  private readonly listeners = new Set<() => void>();

  constructor(initial: TerminalScreen) {
    this.current = initial;
  }

  readScreen(): TerminalScreen {
    return this.current;
  }

  pasteCommand(text: string, onResult: (error: string | null) => void): () => void {
    this.pasted.push(text);
    onResult(null);
    return () => {};
  }

  sendInput(data: string): boolean {
    this.sent.push(data);
    return true;
  }

  onScreenWrite(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  show(next: TerminalScreen): void {
    this.current = next;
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
    expect(composerDraftText({ lines: ["[Pasted text #1 +4 lines]"] })).toBeNull();
  });
});

describe("handOffClaudeDraft", () => {
  beforeEach(() => sessionStorage.clear());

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
  });

  it("moves the input box draft into Chat and empties the box", async () => {
    const { getSessionDraft, handOffClaudeDraft, registerClaudeDraftTerminal } = await load();
    const terminal = new FakeTerminal(box("❯ terminal draft"));
    registerClaudeDraftTerminal("s1", terminal);

    handOffClaudeDraft("s1", "chat");

    expect(terminal.sent).toEqual([CLEAR_ONE_ROW]);
    expect(getSessionDraft("s1")?.text).toBe("terminal draft");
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
