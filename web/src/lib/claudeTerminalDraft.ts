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
  /** When this attach last sent input and last drew output, in `performance.now()` time (0 for never). */
  lastActivity: () => { inputAt: number; outputAt: number };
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
const UNMOVABLE_MARKERS = ["[Pasted text", "[Image #"];
const COLLAPSED_PASTE_RE = /^\[Pasted text #\d+(?: \+(\d+) lines)?\]$/;
// The same edits Claude Code's bridge uses: Space returns focus to the box,
// then Ctrl+K and Ctrl+U (as CSI-u) twice per row empty it from any cursor position.
const KILL_TO_LINE_END = "\x1b[107;5u";
const KILL_TO_LINE_START = "\x1b[117;5u";
const MOVE_TIMEOUT_MS = 30_000;
// The client cannot see when the TUI reads a keystroke, so it waits for a later frame and this long.
const INPUT_SETTLE_MS = 1_000;

/** A frame rule's label (such as the session title), "" when unlabelled, or null for no rule. */
function frameRuleLabel(row: string): string | null {
  const rule = row.trimEnd();
  if (rule.length < MIN_FRAME_RULE_WIDTH) return null;
  const match = FRAME_RULE_RE.exec(rule);
  return match ? (match[1] ?? "") : null;
}

/** Claude Code's input box, or null when absent, scrolled, in shell mode or searching history. */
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
    const typed = text.replace(/\u00a0/g, " ").trimEnd();
    return typed === QUEUED_MESSAGE_HINT ? "" : typed;
  });
  return { lines };
}

function comparable(text: string): string {
  return text.replace(/\s+/g, "");
}

function composerIsEmpty(composer: ClaudeComposer): boolean {
  return composer.lines.every((line) => line === "");
}

/** The box's only content when it is a collapsed paste such as `[Pasted text #2 +3 lines]`. */
function collapsedPaste(composer: ClaudeComposer): string | null {
  const shown = composer.lines.filter((line) => line !== "");
  const placeholder = shown.length === 1 ? shown[0].trim() : "";
  return COLLAPSED_PASTE_RE.test(placeholder) ? placeholder : null;
}

/** Whether the box holds only Claude Code's collapsed placeholder for pasting *text*. */
function showsCollapsedPaste(composer: ClaudeComposer, text: string): boolean {
  const match = COLLAPSED_PASTE_RE.exec(collapsedPaste(composer) ?? "");
  return match !== null && Number(match[1] ?? 0) === text.split("\n").length - 1;
}

/** Whether the rows spell *text* exactly, wrapped or broken only where it has whitespace. */
function rowsSpell(lines: string[], text: string): boolean {
  let offsets = new Set([0]);
  for (const row of lines) {
    const next = new Set<number>();
    for (const offset of offsets) {
      const breakLength = /^ *\n?/.exec(text.slice(offset))?.[0].length ?? 0;
      for (const start of [offset, offset + breakLength]) {
        if (text.startsWith(row, start)) next.add(start + row.length);
      }
    }
    offsets = next;
  }
  return offsets.has(text.length);
}

/** Whether the box shows *text*, verbatim (wrapped anywhere) or as a collapsed paste. */
export function composerShows(composer: ClaudeComposer, text: string): boolean {
  return (
    showsCollapsedPaste(composer, text) ||
    comparable(composer.lines.join("")).includes(comparable(text))
  );
}

// A screen cannot tell a soft wrap from a line break: take one row, or the text moved in.
/** The text a chat composer should take from the box, or null when it cannot be read exactly. */
export function composerDraftText(composer: ClaudeComposer, movedText?: string): string | null {
  const { lines } = composer;
  if (
    movedText !== undefined &&
    (showsCollapsedPaste(composer, movedText) || rowsSpell(lines, movedText))
  ) {
    return movedText;
  }
  if (UNMOVABLE_MARKERS.some((marker) => lines.some((line) => line.includes(marker)))) return null;
  const [first, ...rest] = lines;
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

interface DraftMove {
  text: string;
  terminal: DraftTerminal | null;
  // "sent": written to the TUI but not yet shown; "shown": the box shows it and Chat let it go.
  paste: "waiting" | "sending" | "sent" | "shown";
  // When the paste was sent, and the collapsed placeholder the box first showed it as.
  pastedAt: number;
  placeholder: string | null;
  // Chat came back before the paste showed, so it keeps the draft and the box is emptied.
  recall: boolean;
  check: () => void;
  stop: () => void;
  timer: number;
}

const terminals = new Map<string, DraftTerminal[]>();
// A chat draft on its way into each session's TUI, kept while the box still shows it.
const moves = new Map<string, DraftMove>();

function liveTerminal(sessionId: string): DraftTerminal | undefined {
  return terminals.get(sessionId)?.at(-1);
}

function dropMove(sessionId: string): void {
  const move = moves.get(sessionId);
  if (!move) return;
  moves.delete(sessionId);
  move.stop();
  window.clearTimeout(move.timer);
}

/** Whether the box still shows a moved draft, under the placeholder it was first shown as. */
function stillShown(move: DraftMove, composer: ClaudeComposer): boolean {
  return composerShows(composer, move.text) && collapsedPaste(composer) === move.placeholder;
}

/** Whether each attach's screen can show the input it sent after *knownInputAt*. */
function inputSettled(sessionId: string, knownInputAt: number): boolean {
  const now = performance.now();
  return (terminals.get(sessionId) ?? []).every((terminal) => {
    const { inputAt, outputAt } = terminal.lastActivity();
    return inputAt <= knownInputAt || (outputAt > inputAt && now - inputAt >= INPUT_SETTLE_MS);
  });
}

function sendClear(terminal: DraftTerminal, composer: ClaudeComposer): boolean {
  const presses = 2 * composer.lines.length;
  return terminal.sendInput(
    ` ${KILL_TO_LINE_END.repeat(presses)}${KILL_TO_LINE_START.repeat(presses)}`,
  );
}

function startMove(sessionId: string, terminal: DraftTerminal): void {
  const move = moves.get(sessionId);
  if (!move) return;
  move.stop();
  move.terminal = terminal;
  window.clearTimeout(move.timer);
  if (move.paste !== "shown") {
    move.timer = window.setTimeout(() => dropMove(sessionId), MOVE_TIMEOUT_MS);
  }
  let cancelPaste = () => {};
  const active = () => moves.get(sessionId) === move && move.terminal === terminal;
  const check = () => {
    if (!active() || move.paste === "sending") return;
    const composer = readClaudeComposer(terminal.readScreen());
    if (composer === null) return;
    if (move.paste === "waiting") {
      // A draft already in the box is the TUI's own; the chat draft stays in Chat.
      if (!composerIsEmpty(composer) || movableChatText(getSessionDraft(sessionId)) !== move.text) {
        return dropMove(sessionId);
      }
      move.paste = "sending";
      cancelPaste = terminal.pasteCommand(move.text, (error) => {
        if (!active()) return;
        if (error) return dropMove(sessionId);
        move.paste = "sent";
        move.pastedAt = terminal.lastActivity().inputAt;
      });
      return;
    }
    // Once sent, edited away or replaced in the TUI, the box's next draft is not the moved text.
    if (move.paste === "shown") return stillShown(move, composer) ? undefined : dropMove(sessionId);
    if (!composerShows(composer, move.text)) return;
    if (move.recall) {
      if (movableChatText(getSessionDraft(sessionId)) !== move.text) return dropMove(sessionId);
      const exact = composerDraftText(composer, move.text) === move.text;
      if (exact && inputSettled(sessionId, move.pastedAt) && sendClear(terminal, composer)) {
        dropMove(sessionId);
      }
      return;
    }
    if (movableChatText(getSessionDraft(sessionId)) === move.text) {
      setSessionDraft(sessionId, { text: "", files: [] });
    }
    move.paste = "shown";
    move.placeholder = collapsedPaste(composer);
    window.clearTimeout(move.timer);
  };
  const unsubscribe = terminal.onScreenWrite(check);
  move.check = check;
  move.stop = () => {
    unsubscribe();
    move.terminal = null;
    move.check = () => {};
    // An unfinished paste sent nothing, so another attach can paste it afresh.
    if (move.paste === "sending") {
      move.paste = "waiting";
      cancelPaste();
    }
  };
  check();
}

/** Offer a session's interactive Claude Code terminal for draft handoffs; returns the release. */
export function registerClaudeDraftTerminal(
  sessionId: string,
  terminal: DraftTerminal,
): () => void {
  terminals.set(sessionId, [...(terminals.get(sessionId) ?? []), terminal]);
  if (moves.get(sessionId)?.terminal === null) startMove(sessionId, terminal);
  return () => {
    const remaining = (terminals.get(sessionId) ?? []).filter((entry) => entry !== terminal);
    if (remaining.length > 0) terminals.set(sessionId, remaining);
    else terminals.delete(sessionId);
    const move = moves.get(sessionId);
    if (move?.terminal !== terminal) return;
    const next = liveTerminal(sessionId);
    if (next) startMove(sessionId, next);
    // Unwatched, the box could be sent or replaced, so a shown draft is no longer known.
    else if (move.paste === "shown") dropMove(sessionId);
    else move.stop();
  };
}

/** Paste the chat draft into an empty Claude Code input box, then clear it from Chat. */
function moveChatDraftToTerminal(sessionId: string): void {
  const text = movableChatText(getSessionDraft(sessionId));
  const move = moves.get(sessionId);
  // The earlier paste is still on its way to the box.
  if (move?.paste === "sent") {
    if (text === move.text) move.recall = false;
    return;
  }
  if (move?.paste === "shown" && text === null) return;
  dropMove(sessionId);
  if (text === null) return;
  const timer = window.setTimeout(() => dropMove(sessionId), MOVE_TIMEOUT_MS);
  moves.set(sessionId, {
    text,
    terminal: null,
    paste: "waiting",
    pastedAt: 0,
    placeholder: null,
    recall: false,
    check: () => {},
    stop: () => {},
    timer,
  });
  const terminal = liveTerminal(sessionId);
  if (terminal) startMove(sessionId, terminal);
}

/** Take the draft in Claude Code's input box into the chat draft, then empty the box. */
function moveTerminalDraftToChat(sessionId: string): void {
  const move = moves.get(sessionId);
  // The paste has not shown yet, so Chat keeps the draft and the box is emptied once it shows.
  if (move?.paste === "sent") {
    move.recall = true;
    return move.check();
  }
  const terminal = liveTerminal(sessionId);
  const composer = terminal ? readClaudeComposer(terminal.readScreen()) : null;
  const moved =
    move?.paste === "shown" && (composer === null || stillShown(move, composer)) ? move : undefined;
  if (!moved) dropMove(sessionId);
  if (!terminal || composer === null || composerIsEmpty(composer)) return;
  if (getSessionDraft(sessionId) !== undefined) return;
  const text = composerDraftText(composer, moved?.text);
  if (text === null) return;
  // Clearing the box also erases any keystroke the screen does not show yet.
  const knownInputAt = moved && text === moved.text ? moved.pastedAt : 0;
  if (!inputSettled(sessionId, knownInputAt) || !sendClear(terminal, composer)) return;
  dropMove(sessionId);
  setSessionDraft(sessionId, { text, files: [] });
}

/** Carry a Claude Code session's unsent draft to the view about to show. */
export function handOffClaudeDraft(sessionId: string, view: "chat" | "terminal"): void {
  if (view === "terminal") moveChatDraftToTerminal(sessionId);
  else moveTerminalDraftToChat(sessionId);
}
