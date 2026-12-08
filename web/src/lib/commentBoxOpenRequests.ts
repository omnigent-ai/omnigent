// Asks a mounted comment box to open, show Write, and take the caret at the end of its draft,
// as Quote reply does once it has added its quote. Boxes are named by their draft's key.

import { useEffect, useRef } from "react";

const listeners = new Map<string, Set<() => void>>();
// The boxes showing each draft, which fold when another of them opens.
const openBoxes = new Map<string, Set<{ fold: () => void }>>();

/** The name a box answers to: its draft's key, as one string. */
export function commentBoxName(draftKey: readonly string[]): string {
  return JSON.stringify(draftKey);
}

/** Ask the box for `name` to open; true when one is mounted to hear it. */
export function requestCommentBoxOpen(name: string): boolean {
  const heard = listeners.get(name);
  if (!heard?.size) return false;
  for (const listener of heard) listener();
  return true;
}

/** Run `open` whenever the box for `name` is asked to open. */
export function useCommentBoxOpenRequests(name: string | undefined, open: () => void): void {
  const latest = useRef(open);
  latest.current = open;
  useEffect(() => {
    if (!name) return;
    const listener = () => latest.current();
    let heard = listeners.get(name);
    if (!heard) {
      heard = new Set();
      listeners.set(name, heard);
    }
    heard.add(listener);
    return () => {
      heard.delete(listener);
      if (heard.size === 0) listeners.delete(name);
    };
  }, [name]);
}

/**
 * Keep one of the boxes showing a draft open at a time: when this one opens, the others for
 * `name` fold, keeping the draft they share; `fold` is how this one folds when another opens.
 */
export function useOneOpenCommentBox(
  name: string | undefined,
  expanded: boolean,
  fold: () => void,
): void {
  const latest = useRef(fold);
  latest.current = fold;
  const box = useRef({ fold: () => latest.current() }).current;
  useEffect(() => {
    if (!name) return;
    let boxes = openBoxes.get(name);
    if (!boxes) {
      boxes = new Set();
      openBoxes.set(name, boxes);
    }
    boxes.add(box);
    return () => {
      boxes.delete(box);
      if (boxes.size === 0) openBoxes.delete(name);
    };
  }, [name, box]);
  useEffect(() => {
    if (!name || !expanded) return;
    for (const other of openBoxes.get(name) ?? []) {
      if (other !== box) other.fold();
    }
  }, [name, expanded, box]);
}
