// The /model argument list's state: open while the draft reads "/model <token>" with the
// caret collapsed at its end; ↑/↓ or Ctrl-N/P to highlight, ↵ to choose, ⇥ to fill, Esc to hide.

import { useMemo, useState } from "react";
import type {
  ComposerKeyboardEvent,
  ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { readlineListStep } from "@/lib/listNavigationKeys";
import {
  exactMatchIndex,
  rankModelArgumentRows,
  slashModelFilter,
  type ModelArgumentRow,
} from "@/lib/modelArgument";

/** The composer keydown slice the list reads; the composer's own keydown satisfies it. */
export type SlashModelKeyEvent = Pick<
  ComposerKeyboardEvent,
  | "key"
  | "code"
  | "altKey"
  | "ctrlKey"
  | "metaKey"
  | "shiftKey"
  | "defaultPrevented"
  | "preventDefault"
>;

export interface UseSlashModelArgumentOptions {
  text: string;
  /** The draft's session; another one starts with the list not dismissed. */
  draftKey: string | null;
  rows: readonly ModelArgumentRow[];
  /** The surface gate: rendered engine, offered command, editable, focused, nothing else open. */
  allowOpen: boolean;
  /** Run "/model <value>", as typing it and pressing Enter would. */
  onChoose: (value: string) => void;
  /** Replace the draft with the completed text. */
  setText: (text: string) => void;
}

export interface UseSlashModelArgumentResult {
  open: boolean;
  /** Esc hid the list for this unchanged draft; a changed draft un-hides it. */
  dismissed: boolean;
  rows: readonly ModelArgumentRow[];
  /** The highlighted row, or -1 with nothing highlighted. */
  index: number;
  /** Handles one keydown, returning true when the list consumed it. */
  handleKey: (
    event: SlashModelKeyEvent,
    intent: { shouldPreferSendOverCompletion: boolean },
  ) => boolean;
  choose: (row: ModelArgumentRow) => void;
  /** Report the input's selection, as its change and select events do. */
  onSelectionChange: (target: ComposerTextTarget) => void;
}

export function useSlashModelArgument({
  text,
  draftKey,
  rows,
  allowOpen,
  onChoose,
  setText,
}: UseSlashModelArgumentOptions): UseSlashModelArgumentResult {
  // The caret as the input last reported it for this text; unreported, the end of the draft.
  const [selection, setSelection] = useState<{ text: string; start: number; end: number } | null>(
    null,
  );
  const known = selection?.text === text;
  const collapsed = !known || selection.start === selection.end;
  const caret = known ? selection.start : text.length;
  const filter = allowOpen && collapsed ? slashModelFilter(text, caret) : null;
  const ranked = useMemo(() => rankModelArgumentRows(rows, filter ?? ""), [rows, filter]);

  // Esc puts the list away for this draft only: any edit or another session brings it back.
  const [dismissed, setDismissed] = useState<{ text: string; draftKey: string | null } | null>(
    null,
  );
  const [previous, setPrevious] = useState({ text, draftKey });
  if (previous.text !== text || previous.draftKey !== draftKey) {
    setPrevious({ text, draftKey });
    if (dismissed !== null && (dismissed.text !== text || dismissed.draftKey !== draftKey)) {
      setDismissed(null);
    }
  }
  // A filter that matches nothing closes the list: arrows reach the editor and Enter
  // submits the text as typed.
  // Whether Esc put the list away for this unchanged draft; the caller's submit
  // intercept yields while it holds, so Esc then submit falls through as today.
  const isDismissed = dismissed?.text === text && dismissed.draftKey === draftKey;
  const open = filter !== null && ranked.length > 0 && !isDismissed;

  // One set of rows carries one highlight: a new draft, session or row set starts over.
  const rowsKey = open
    ? `${draftKey ?? ""}\u0000${filter}\u0000${ranked.map((row) => row.value).join("\u0000")}`
    : "";
  const [highlight, setHighlight] = useState<{ key: string; index: number }>({
    key: "",
    index: -1,
  });
  if (highlight.key !== "" && highlight.key !== rowsKey) setHighlight({ key: "", index: -1 });
  let index = -1;
  if (open)
    index = highlight.key === rowsKey ? highlight.index : exactMatchIndex(ranked, filter ?? "");

  const choose = (row: ModelArgumentRow) => {
    if (open) onChoose(row.value);
  };

  const move = (by: number) => {
    const count = ranked.length;
    if (count === 0) return;
    let next = (index + by + count) % count;
    // From no highlight, ↓ starts at the top and ↑ at the bottom.
    if (index < 0) next = by > 0 ? 0 : count - 1;
    setHighlight({ key: rowsKey, index: next });
  };

  function handleKey(
    event: SlashModelKeyEvent,
    { shouldPreferSendOverCompletion }: { shouldPreferSendOverCompletion: boolean },
  ): boolean {
    if (!open) return false;
    if (event.key === "Escape") {
      event.preventDefault();
      setDismissed({ text, draftKey });
      return true;
    }
    if (event.metaKey === true || event.altKey === true || event.shiftKey === true) return false;
    // Ctrl-N/Ctrl-P step the list; other chords, modified arrows included, reach the editor.
    const step = event.ctrlKey === true ? readlineListStep(event) : null;
    if (step !== null) {
      event.preventDefault();
      move(step === "next" ? 1 : -1);
      return true;
    }
    if (event.ctrlKey === true) return false;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      move(event.key === "ArrowDown" ? 1 : -1);
      return true;
    }
    // The send chord in Mod+Enter mode sends, whichever row is highlighted.
    if (shouldPreferSendOverCompletion) return false;
    const row = index >= 0 ? ranked[index] : undefined;
    if (row === undefined) return false;
    if (event.key === "Tab") {
      event.preventDefault();
      setText(`/model ${row.value}`);
      return true;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      choose(row);
      return true;
    }
    return false;
  }

  const onSelectionChange = (target: ComposerTextTarget) => {
    const next = { text: target.value, start: target.selectionStart, end: target.selectionEnd };
    setSelection((current) =>
      current?.text === next.text && current.start === next.start && current.end === next.end
        ? current
        : next,
    );
  };

  return {
    open,
    dismissed: isDismissed,
    rows: ranked,
    index,
    handleKey,
    choose,
    onSelectionChange,
  };
}
