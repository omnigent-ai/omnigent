// The argument stage's menu state and keys: the highlighted choice, ↑/↓ to move, ↵ to choose,
// ⇥ to fill the draft without running, and Esc to put the menu away until the draft changes.

import { useLayoutEffect, useRef, useState, type RefObject } from "react";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import { slashArgumentStage, type SlashArgumentStage } from "@/lib/slashArgumentStage";
import { MODEL_RESET_KEYWORDS, tabCompletesRow, type ModelPickerRow } from "@/lib/modelPickerRows";
import type { CatalogStatus } from "@/lib/types";
import {
  holdReadlineStep,
  isListEventBlocked,
  normalizeListEvent,
  readlineListStep,
} from "@/lib/listNavigationKeys";
import type { SlashCompletionKeyEvent, SlashCompletionKeyIntent } from "./useSlashCompletion";

export interface UseSlashArgumentStageOptions {
  text: string;
  /** The draft's session; another one starts with the menu not dismissed. */
  draftKey: string | null;
  /** The session's projected model rows. */
  rows: readonly ModelPickerRow[];
  status: CatalogStatus;
  retry?: () => void;
  /**
   * Surface-level gate: the engine that shows the stage, focus, an editable draft with no
   * attachments, quotes, mention menu or pending prompt. Choosing re-checks it when it runs.
   */
  allowOpen: boolean;
  /** The input, so a completed draft puts its caret after the completion. */
  targetRef: RefObject<ComposerTextTarget | null>;
  /** Apply the selected picker row; the filter it was chosen under. */
  onChoose: (row: ModelPickerRow, filter: string) => void;
  /** Replace the draft with `text`, as a completion does. */
  setText: (text: string) => void;
}

type ArgumentKeyEvent = SlashCompletionKeyEvent & {
  code?: string;
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
  defaultPrevented?: boolean;
  nativeEvent?: { isComposing?: boolean; keyCode?: number };
};

export interface UseSlashArgumentStageResult {
  open: boolean;
  active: boolean;
  stage: SlashArgumentStage | null;
  /** The highlighted row: a choice in `stage.options`, or the Retry row; -1 with none. */
  index: number;
  /** Handles one keydown, returning true when the stage consumed it. */
  handleKey: (event: ArgumentKeyEvent, intent: SlashCompletionKeyIntent) => boolean;
  choose: (option: ModelPickerRow) => void;
  /** Runs the Retry row's refetch, only while the stage still allows it. */
  retry: () => void;
  complete: (command: string, value: string) => void;
  /** Report the input's selection, as its change and select events do. */
  onSelectionChange: (target: ComposerTextTarget) => void;
}

export function useSlashArgumentStage({
  text,
  draftKey,
  rows,
  status,
  retry,
  allowOpen,
  targetRef,
  onChoose,
  setText,
}: UseSlashArgumentStageOptions): UseSlashArgumentStageResult {
  // The caret as the input last reported it for this text; unreported, the end of the draft.
  const [selection, setSelection] = useState<{ text: string; start: number; end: number } | null>(
    null,
  );
  const known = selection?.text === text;
  const collapsed = !known || selection.start === selection.end;
  const caret = known ? selection.start : text.length;
  const stage =
    allowOpen && collapsed ? slashArgumentStage(text, caret, rows, status, retry) : null;
  const allowRef = useRef(allowOpen);
  allowRef.current = allowOpen;

  // Esc puts the menu away for this draft only: any edit or another session brings it back.
  const [dismissed, setDismissed] = useState<{ text: string; draftKey: string | null } | null>(
    null,
  );
  const [previous, setPrevious] = useState({ text, draftKey });
  if (previous.text !== text || previous.draftKey !== draftKey) {
    setPrevious({ text, draftKey });
    if (dismissed && (dismissed.text !== text || dismissed.draftKey !== draftKey)) {
      setDismissed(null);
    }
  }
  const isDismissed = dismissed?.text === text && dismissed.draftKey === draftKey;
  const open = stage !== null && !isDismissed;

  // After a failed load the list ends with a Retry row, reachable like any other.
  const retryIndex =
    stage !== null && stage.status === "error" && stage.retry ? stage.options.length : -1;
  const count = (stage?.options.length ?? 0) + (retryIndex >= 0 ? 1 : 0);
  // Reset the highlight whenever the filter, session, choices or Retry row changes,
  // even if the same rows later return.
  const rowsKey = stage
    ? JSON.stringify([
        draftKey,
        text,
        ...stage.options.map((option) => `${option.key}:${option.checked}:${option.disabled}`),
        retryIndex >= 0 ? "\u0000retry" : "",
      ])
    : "";
  const [highlight, setHighlight] = useState({ key: "", index: 0 });
  if (highlight.key !== "" && highlight.key !== rowsKey) setHighlight({ key: "", index: 0 });
  // Auto-highlight only what Enter may apply: the checked usable row on an empty
  // filter, or a usable exact id/label match once something is typed. A filter
  // that reads as a reset keyword stays with the handler below, like Tab does.
  let startIndex = -1;
  if (stage) {
    if (stage.filter === "") {
      const checked = stage.options.findIndex((option) => option.checked && !option.disabled);
      if (checked >= 0) startIndex = checked;
    } else if (!MODEL_RESET_KEYWORDS.includes(stage.filter.toLowerCase())) {
      const filter = stage.filter.toLowerCase();
      startIndex = stage.options.findIndex(
        (option) =>
          !option.disabled &&
          (option.id?.toLowerCase() === filter || option.label.toLowerCase() === filter),
      );
    }
  }
  let index = startIndex;
  if (count === 0) index = -1;
  else if (highlight.key === rowsKey && highlight.index < count) index = highlight.index;
  const move = (by: number) => {
    let nextIndex = (index + by + count) % count;
    if (index < 0) nextIndex = by > 0 ? 0 : count - 1;
    setHighlight({ key: rowsKey, index: nextIndex });
  };

  // A row clicked, or a key pressed, after the draft locked does nothing.
  const choose = (option: ModelPickerRow) => {
    if (stage && allowRef.current && !option.disabled) onChoose(option, stage.filter);
  };
  const runRetry = () => {
    if (stage && allowRef.current) stage.retry?.();
  };

  // A completed draft puts the caret after the completion once React has committed it.
  const pendingCaret = useRef<{ text: string; caret: number } | null>(null);
  useLayoutEffect(() => {
    const pending = pendingCaret.current;
    if (!pending) return;
    pendingCaret.current = null;
    if (text !== pending.text) return;
    const target = targetRef.current;
    if (!target || target.value !== pending.text) return;
    target.focus({ preventScroll: true });
    target.setSelectionRange(pending.caret, pending.caret);
    setSelection({ text: pending.text, start: pending.caret, end: pending.caret });
  }, [text, targetRef]);
  const complete = (command: string, value: string) => {
    const completed = `${command} ${value}`;
    if (completed === text) {
      pendingCaret.current = null;
      const target = targetRef.current;
      if (target && target.value === completed) {
        target.focus({ preventScroll: true });
        target.setSelectionRange(completed.length, completed.length);
        setSelection({ text: completed, start: completed.length, end: completed.length });
      }
      return;
    }
    pendingCaret.current = { text: completed, caret: completed.length };
    setText(completed);
  };

  function handleKey(
    event: ArgumentKeyEvent,
    { shouldPreferSendOverCompletion }: SlashCompletionKeyIntent,
  ): boolean {
    if (!open || !stage) return false;
    // An IME composition owns its keys, and an already-handled event is not ours.
    if (isListEventBlocked(event)) return false;
    if (event.key === "Escape") {
      event.preventDefault();
      setDismissed({ text, draftKey });
      return true;
    }
    if (count === 0) return holdReadlineStep(event);
    const step = readlineListStep(normalizeListEvent(event));
    const plainArrow = !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
    if ((plainArrow && event.key === "ArrowDown") || step === "next") {
      event.preventDefault();
      move(1);
      return true;
    }
    if ((plainArrow && event.key === "ArrowUp") || step === "previous") {
      event.preventDefault();
      move(-1);
      return true;
    }
    // The send chord in ⌘↵ mode sends, whichever row is highlighted.
    if (shouldPreferSendOverCompletion || event.altKey || event.ctrlKey || event.metaKey)
      return false;
    if (index >= 0 && index === retryIndex && !event.shiftKey) {
      if (event.key === "Enter") {
        event.preventDefault();
        runRetry();
        return true;
      }
      if (event.key === "Tab") {
        event.preventDefault();
        return true;
      }
    }
    const option = stage.options[index];
    // Tab fills an id Enter would apply unchanged; with rows listed it
    // otherwise keeps focus instead of jumping out of the draft.
    if (event.key === "Tab" && !event.shiftKey) {
      event.preventDefault();
      if (option && allowRef.current && tabCompletesRow(option)) complete(stage.command, option.id);
      return true;
    }
    if (!option) return false;
    if (option.disabled && event.key === "Enter" && !event.shiftKey) return false;
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      choose(option);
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
    active: stage !== null,
    stage: open ? stage : null,
    index: open ? index : -1,
    handleKey,
    choose,
    retry: runRetry,
    complete,
    onSelectionChange,
  };
}
