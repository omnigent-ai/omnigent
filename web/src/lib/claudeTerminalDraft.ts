import { getSessionDraft, setSessionDraft, type SessionDraft } from "./sessionDrafts";

/** The terminal a Claude Code session's TUI runs in. */
export const CLAUDE_TERMINAL_ID = "terminal_claude_main";

/** A terminal's visible rows, and the same rows with faint (dim) text blanked out. */
export interface TerminalScreen {
  rows: string[];
  typedRows: string[];
}

/** The parts of a live, interactive terminal attach that a draft handoff uses. */
export interface DraftTerminal {
  readScreen: () => TerminalScreen;
  pasteCommand: (text: string, onResult: (error: string | null) => void) => () => void;
  sendInput: (data: string) => boolean;
  onScreenWrite: (listener: () => void) => () => void;
}

/** Claude Code's input box as the screen shows it. */
export interface ClaudeComposer {
  /** Typed text on each row of the box, without the prompt glyph or indent. */
  lines: string[];
}

const PROMPT_GLYPH = "❯";
const FRAME_RULE_RE = /^[╭╰]?─+(?: ([^─│]+) ─+)?[╮╯]?$/;
const MIN_FRAME_RULE_WIDTH = 20;
const SCROLLED_BOX_LABEL_RE = /^↑ \d+ more$/;
const QUEUED_MESSAGE_HINT = "Press up to edit queued messages";
const HISTORY_SEARCH_MARKERS = ["search prompts:", "no matching prompt:"];
const PASTED_TEXT_MARKER = "[Pasted text";
const UNMOVABLE_MARKERS = [PASTED_TEXT_MARKER, "[Image #"];
// The same edits Claude Code's bridge uses: Space returns focus to the box,
// then Ctrl+K and Ctrl+U (as CSI-u) twice per row empty it from any cursor position.
const KILL_TO_LINE_END = "\x1b[107;5u";
const KILL_TO_LINE_START = "\x1b[117;5u";
const MOVE_TIMEOUT_MS = 10_000;

/** A frame rule's label (such as the session title), "" when unlabelled, or null for no rule. */
function frameRuleLabel(row: string): string | null {
  const rule = row.trimEnd();
  if (rule.length < MIN_FRAME_RULE_WIDTH) return null;
  const match = FRAME_RULE_RE.exec(rule);
  return match ? (match[1] ?? "") : null;
}

/**
 * Read Claude Code's chat input box: the rows between the last two frame rules,
 * led by the prompt glyph. Returns null for a shell-mode box, a scrolled or
 * clipped box, the history search, or a screen with no input box.
 */
export function readClaudeComposer(screen: TerminalScreen): ClaudeComposer | null {
  const { rows, typedRows } = screen;
  const rules = rows.flatMap((row, index) => (frameRuleLabel(row) === null ? [] : [index]));
  if (rules.length < 2) return null;
  const [opening, closing] = rules.slice(-2);
  if (SCROLLED_BOX_LABEL_RE.test(frameRuleLabel(rows[opening])?.trim() ?? "")) return null;
  const below = rows.slice(closing + 1);
  if (below.some((row) => row.startsWith(PROMPT_GLYPH))) return null;
  if (below.some((row) => HISTORY_SEARCH_MARKERS.some((marker) => row.includes(marker)))) {
    return null;
  }
  let glyphRow = opening + 1;
  while (glyphRow < closing && rows[glyphRow].trim() === "") glyphRow += 1;
  if (glyphRow === closing || !rows[glyphRow].startsWith(PROMPT_GLYPH)) return null;
  const lines = typedRows.slice(glyphRow, closing).map((row, index) => {
    const text =
      index === 0
        ? row.slice(PROMPT_GLYPH.length).replace(/^[ \u00a0]/, "")
        : row.replace(/^ {1,2}/, "");
    return text
      .replace(/\u00a0/g, " ")
      .replace(QUEUED_MESSAGE_HINT, "")
      .trimEnd();
  });
  return { lines };
}

function comparable(text: string): string {
  return text.replace(/\s+/g, "");
}

function composerIsEmpty(composer: ClaudeComposer): boolean {
  return composer.lines.every((line) => line === "");
}

/** Whether the box shows *text*, verbatim (wrapped anywhere) or as a collapsed paste. */
export function composerShows(composer: ClaudeComposer, text: string): boolean {
  const shown = composer.lines.join("");
  return shown.includes(PASTED_TEXT_MARKER) || comparable(shown).includes(comparable(text));
}

/**
 * The text a chat composer should take from the box. A single row is exact;
 * a taller draft only when it is the text moved in, since the screen cannot
 * tell a soft wrap from a line break.
 */
export function composerDraftText(composer: ClaudeComposer, movedText?: string): string | null {
  const shown = composer.lines.join("\n");
  if (UNMOVABLE_MARKERS.some((marker) => shown.includes(marker))) return null;
  if (movedText !== undefined && comparable(shown) === comparable(movedText)) return movedText;
  const [first, ...rest] = composer.lines;
  if (rest.some((line) => line !== "")) return null;
  return first.trim() || null;
}

/** A chat draft's text when the TUI can hold all of it: plain text, no `!` shell prefix. */
export function movableChatText(draft: SessionDraft | undefined): string | null {
  if (!draft || draft.files.length > 0 || draft.replyDraft || draft.reviewComments?.length) {
    return null;
  }
  if (draft.mentions && (draft.mentions.files.length > 0 || draft.mentions.sessions.length > 0)) {
    return null;
  }
  const text = draft.text.trim();
  return text === "" || text.startsWith("!") ? null : text;
}

const terminals = new Map<string, DraftTerminal[]>();
// What this tab pasted into each session's TUI, so a wrapped draft returns verbatim.
const movedTexts = new Map<string, string>();
const pendingMoves = new Map<string, { text: string; stop: () => void; timer: number }>();

function liveTerminal(sessionId: string): DraftTerminal | undefined {
  return terminals.get(sessionId)?.at(-1);
}

function cancelPendingMove(sessionId: string): void {
  const move = pendingMoves.get(sessionId);
  if (!move) return;
  pendingMoves.delete(sessionId);
  move.stop();
  window.clearTimeout(move.timer);
}

function startMove(sessionId: string, terminal: DraftTerminal): void {
  const move = pendingMoves.get(sessionId);
  if (!move) return;
  move.stop();
  let pasted = false;
  let cancelPaste = () => {};
  const check = () => {
    if (pendingMoves.get(sessionId) !== move) return;
    const composer = readClaudeComposer(terminal.readScreen());
    if (composer === null) return;
    if (!pasted) {
      // A draft already in the box is the TUI's own; the chat draft stays in Chat.
      if (!composerIsEmpty(composer)) return cancelPendingMove(sessionId);
      pasted = true;
      cancelPaste = terminal.pasteCommand(move.text, (error) => {
        if (error) cancelPendingMove(sessionId);
        else movedTexts.set(sessionId, move.text);
      });
      return;
    }
    if (!composerShows(composer, move.text)) return;
    if (movableChatText(getSessionDraft(sessionId)) === move.text) {
      setSessionDraft(sessionId, { text: "", files: [] });
    }
    cancelPendingMove(sessionId);
  };
  const unsubscribe = terminal.onScreenWrite(check);
  move.stop = () => {
    unsubscribe();
    cancelPaste();
  };
  check();
}

/** Offer a session's interactive Claude Code terminal for draft handoffs; returns the release. */
export function registerClaudeDraftTerminal(
  sessionId: string,
  terminal: DraftTerminal,
): () => void {
  terminals.set(sessionId, [...(terminals.get(sessionId) ?? []), terminal]);
  startMove(sessionId, terminal);
  return () => {
    const remaining = (terminals.get(sessionId) ?? []).filter((entry) => entry !== terminal);
    if (remaining.length > 0) terminals.set(sessionId, remaining);
    else terminals.delete(sessionId);
    if (liveTerminal(sessionId) === undefined) pendingMoves.get(sessionId)?.stop();
  };
}

/** Paste the chat draft into an empty Claude Code input box, then clear it from Chat. */
function moveChatDraftToTerminal(sessionId: string): void {
  cancelPendingMove(sessionId);
  const text = movableChatText(getSessionDraft(sessionId));
  if (text === null) return;
  const timer = window.setTimeout(() => cancelPendingMove(sessionId), MOVE_TIMEOUT_MS);
  pendingMoves.set(sessionId, { text, stop: () => {}, timer });
  const terminal = liveTerminal(sessionId);
  if (terminal) startMove(sessionId, terminal);
}

/** Take the draft in Claude Code's input box into the chat draft, then empty the box. */
function moveTerminalDraftToChat(sessionId: string): void {
  cancelPendingMove(sessionId);
  const movedText = movedTexts.get(sessionId);
  movedTexts.delete(sessionId);
  const terminal = liveTerminal(sessionId);
  const chatDraft = getSessionDraft(sessionId);
  if (!terminal || (chatDraft && movableChatText(chatDraft) !== movedText)) return;
  const composer = readClaudeComposer(terminal.readScreen());
  if (composer === null || composerIsEmpty(composer)) return;
  const text = composerDraftText(composer, movedText);
  if (text === null) return;
  const presses = 2 * composer.lines.length;
  const clear = ` ${KILL_TO_LINE_END.repeat(presses)}${KILL_TO_LINE_START.repeat(presses)}`;
  if (!terminal.sendInput(clear)) return;
  setSessionDraft(sessionId, { text, files: [] });
}

/**
 * Carry a Claude Code session's unsent draft to the view about to show, so one
 * draft follows the session across the Chat/Terminal switch.
 */
export function handOffClaudeDraft(sessionId: string, view: "chat" | "terminal"): void {
  if (view === "terminal") moveChatDraftToTerminal(sessionId);
  else moveTerminalDraftToChat(sessionId);
}
