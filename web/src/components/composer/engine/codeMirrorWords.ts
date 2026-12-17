// Word moves and deletes for the CodeMirror composer. CodeMirror's group commands take a run of
// letters as one word, so unspaced Chinese or Japanese text moves and deletes whole; these stop
// at the browser's word boundaries inside such a run, as a textarea does.

import {
  cursorGroupLeft,
  cursorGroupRight,
  deleteGroupBackward,
  deleteGroupForward,
  selectGroupLeft,
  selectGroupRight,
} from "@codemirror/commands";
import { EditorSelection, type EditorState, type StateCommand } from "@codemirror/state";
import { Direction, type Command, type EditorView, type KeyBinding } from "@codemirror/view";
import { coverAtomicRanges } from "./codeMirrorReadline";

const wordSegmenter =
  typeof Intl.Segmenter === "function"
    ? new Intl.Segmenter(undefined, { granularity: "word" })
    : null;

const CHINESE_OR_JAPANESE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/u;

/**
 * Where a group move or delete from `head` that would reach `end` stops instead: the first word
 * boundary on the way when the group holds Chinese or Japanese text, and `end` otherwise.
 */
function wordBoundaryInGroup(state: EditorState, head: number, end: number): number {
  const forward = end > head;
  let from = Math.min(head, end);
  let to = Math.max(head, end);
  if (!wordSegmenter || !CHINESE_OR_JAPANESE.test(state.sliceDoc(from, to))) return end;
  // The rest of the caret's word, so a caret inside a word segments it whole.
  const line = state.doc.lineAt(head);
  const spaceAt = (position: number) => /\s/.test(line.text[position - line.from] ?? " ");
  if (forward) while (!spaceAt(from - 1)) from -= 1;
  else while (!spaceAt(to)) to += 1;
  let boundary = end;
  for (const { segment, index } of wordSegmenter.segment(state.sliceDoc(from, to))) {
    const start = from + index;
    if (!/\S/.test(segment)) continue;
    if (forward && start + segment.length > head) return Math.min(start + segment.length, end);
    if (!forward && start < head) boundary = Math.max(start, end);
  }
  return boundary;
}

/** `boundary`, or the far edge of a mention or card it falls inside. */
function outsideAtomicRanges(view: EditorView, boundary: number, forward: boolean): number {
  const [from, to] = coverAtomicRanges(view, boundary, boundary);
  return forward ? to : from;
}

function ltrAtCursor(view: EditorView): boolean {
  return view.textDirectionAt(view.state.selection.main.head) === Direction.LTR;
}

/** `groupMove`, stopping at a word boundary; `extend` keeps the anchor, as Shift does. */
function moveByWord(groupMove: Command, extend: boolean, rightward: boolean): Command {
  return (view) => {
    let range = view.state.selection.main;
    if (!extend && !range.empty) return groupMove(view);
    const forward = rightward === ltrAtCursor(view);
    if (range.undirectional && range.head >= range.anchor !== forward) {
      range = EditorSelection.range(range.head, range.anchor);
    }
    const groupEnd = view.moveByGroup(range, forward).head;
    const boundary = wordBoundaryInGroup(view.state, range.head, groupEnd);
    if (boundary === groupEnd) return groupMove(view);
    const head = outsideAtomicRanges(view, boundary, boundary > range.head);
    view.dispatch({
      selection: extend
        ? EditorSelection.range(range.anchor, head)
        : EditorSelection.cursor(head, head > range.head ? -1 : 1),
      scrollIntoView: true,
      userEvent: "select",
    });
    return true;
  };
}

/** `groupDelete` from the caret, stopping at a word boundary. */
function deleteByWord(groupDelete: StateCommand, forward: boolean): Command {
  return (view) => {
    const { state } = view;
    const range = state.selection.main;
    if (state.readOnly || !range.empty) return groupDelete(view);
    // Ask the group delete where it would stop, without letting it edit.
    let groupEnd = range.head;
    groupDelete({
      state,
      dispatch: (transaction) =>
        transaction.changes.iterChangedRanges((from, to) => (groupEnd = forward ? to : from)),
    });
    const boundary = wordBoundaryInGroup(state, range.head, groupEnd);
    if (boundary === groupEnd) return groupDelete(view);
    const [from, to] = coverAtomicRanges(
      view,
      Math.min(range.head, boundary),
      Math.max(range.head, boundary),
    );
    view.dispatch({
      changes: { from, to },
      scrollIntoView: true,
      userEvent: forward ? "delete.forward" : "delete.backward",
    });
    return true;
  };
}

const BY_WORD = new Map<Command, Command>([
  [cursorGroupLeft, moveByWord(cursorGroupLeft, false, false)],
  [cursorGroupRight, moveByWord(cursorGroupRight, false, true)],
  [selectGroupLeft, moveByWord(selectGroupLeft, true, false)],
  [selectGroupRight, moveByWord(selectGroupRight, true, true)],
  [deleteGroupBackward, deleteByWord(deleteGroupBackward, false)],
  [deleteGroupForward, deleteByWord(deleteGroupForward, true)],
]);

/** `binding` with CodeMirror's group commands swapped for ones that stop at word boundaries. */
export function byWordBinding(binding: KeyBinding): KeyBinding {
  const run = binding.run && BY_WORD.get(binding.run);
  const shift = binding.shift && BY_WORD.get(binding.shift);
  if (!run && !shift) return binding;
  return { ...binding, run: run || binding.run, shift: shift || binding.shift };
}
