// Asks a mounted comment box to open, show Write, and take the caret at the end of its draft,
// as Quote reply does once it has added its quote. Boxes are named by their draft's key.

import {
  createContext,
  createElement,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";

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

// One view's ⌘K Add a comment, shared with that view's other controls: a second view of the
// same PR, such as its own tab and the list's, keeps its own.
type ShareAddComment = Dispatch<SetStateAction<PaletteCommand | undefined>>;
const ShareAddCommentContext = createContext<ShareAddComment | null>(null);
const AddCommentContext = createContext<PaletteCommand | undefined>(undefined);

/** Where a PR view's comment box shares its Add a comment with the view's other controls. */
export function AddCommentCommandScope({ children }: { children: ReactNode }) {
  const [command, share] = useState<PaletteCommand>();
  return createElement(
    ShareAddCommentContext.Provider,
    { value: share },
    createElement(AddCommentContext.Provider, { value: command }, children),
  );
}

/** Share the box's Add a comment within its view, so a control there runs the same command. */
export function useShareAddCommentCommand(command: PaletteCommand | undefined): void {
  const share = useContext(ShareAddCommentContext);
  useEffect(() => {
    if (!share || !command) return;
    share(command);
    return () => share((shared) => (shared === command ? undefined : shared));
  }, [share, command]);
}

/** The Add a comment command this view's comment box offers now, if it offers one. */
export function useAddCommentCommand(): PaletteCommand | undefined {
  return useContext(AddCommentContext);
}
