// Asks a mounted comment box to open, show Write, and take the caret at the end of its draft,
// as Quote reply does once it has added its quote. Boxes are named by their draft's key.

import { useEffect, useRef } from "react";
import { create } from "zustand";

import type { PaletteCommand } from "@/store/paletteCommands";

const listeners = new Map<string, Set<() => void>>();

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

// Each mounted box's ⌘K Add a comment, by name, while the box offers it.
const useAddCommentCommands = create<Record<string, PaletteCommand>>(() => ({}));

/** Share the box's Add a comment command under `name`, so a control elsewhere runs the same one. */
export function useShareAddCommentCommand(
  name: string | undefined,
  command: PaletteCommand | undefined,
): void {
  useEffect(() => {
    if (!name || !command) return;
    useAddCommentCommands.setState({ [name]: command });
    return () =>
      useAddCommentCommands.setState((shared) => {
        if (shared[name] !== command) return shared;
        const { [name]: _withdrawn, ...rest } = shared;
        return rest;
      }, true);
  }, [name, command]);
}

/** The Add a comment command the box for `name` offers now, if it offers one. */
export function useAddCommentCommand(name: string | undefined): PaletteCommand | undefined {
  return useAddCommentCommands((shared) => (name ? shared[name] : undefined));
}
