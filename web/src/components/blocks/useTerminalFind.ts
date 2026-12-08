// Find state for one terminal: whether its find bar is open, the query and options, and the
// match count. ⌘F opens it through findRouting while focus is in the terminal.

import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { DEFAULT_FIND_OPTIONS, type FindOptions } from "@/components/FindBar";
import { useFindSurface } from "@/lib/findRouting";
import {
  isSearchableQuery,
  readFindHighlight,
  terminalFindColors,
  terminalFindStatus,
  terminalSearchOptions,
  type TerminalFindAnchor,
  type TerminalFindResults,
} from "./terminalFind";
import type { TerminalSession } from "./TerminalSession";

/** What find needs from a live terminal. */
export type TerminalFindTarget = Pick<
  TerminalSession,
  "find" | "clearFind" | "onFindResults" | "focus" | "findAnchor" | "restoreFind" | "onScreenWrite"
>;

/** The selected match of a query, kept so a reconnected terminal selects the same one. */
interface SelectedMatch {
  query: string;
  match: TerminalFindAnchor;
}

export interface UseTerminalFindOptions {
  /** The terminal's root: ⌘F opens this find while focus is inside it. */
  root: RefObject<HTMLElement | null>;
  /** The attached session, or null while none is. */
  getTarget: () => TerminalFindTarget | null;
  /** Changes when a session attaches or connects, so an open find searches it again. */
  targetKey: unknown;
  /** Whether the terminal is on screen; a hidden one offers no find. */
  shown: boolean;
  /** The terminal's background, which the match colors are blended into. */
  background: string;
}

export interface TerminalFind {
  open: boolean;
  /** Changes on every open request, so the bar focuses its query again. */
  focusRequest: number;
  query: string;
  setQuery: (query: string) => void;
  options: FindOptions;
  setOptions: (options: FindOptions) => void;
  status: string;
  hasMatches: boolean;
  next: () => void;
  previous: () => void;
  openFind: () => void;
  /** Closes the bar, removes the highlights, and gives the terminal the keyboard back. */
  close: () => void;
}

export function useTerminalFind({
  root,
  getTarget,
  targetKey,
  shown,
  background,
}: UseTerminalFindOptions): TerminalFind {
  const [open, setOpen] = useState(false);
  const [focusRequest, setFocusRequest] = useState(0);
  const [query, setQuery] = useState("");
  const [options, setOptions] = useState<FindOptions>(DEFAULT_FIND_OPTIONS);
  const [results, setResults] = useState<TerminalFindResults | null>(null);
  const selected = useRef<SelectedMatch | null>(null);
  // Stops waiting for a reconnected terminal's output to show the selected match again.
  const stopRestoring = useRef<(() => void) | null>(null);

  const openFind = useCallback(() => {
    setOpen(true);
    setFocusRequest((request) => request + 1);
  }, []);
  const isActive = useCallback(
    () => root.current?.contains(document.activeElement) ?? false,
    [root],
  );
  useFindSurface(shown ? { isActive, openFind } : null);

  const searchable = isSearchableQuery(query, options);
  const searchOptions = useMemo(
    () => terminalSearchOptions(options, terminalFindColors(background, readFindHighlight())),
    [options, background],
  );

  useEffect(() => {
    if (!open) return;
    return getTarget()?.onFindResults(setResults);
  }, [open, getTarget, targetKey]);

  // Each change (query, options, theme, reconnect) searches afresh in place: the selected match
  // stays while it still matches, in a reconnected terminal too. Only Enter and Shift+Enter move.
  useEffect(() => {
    if (!open) return;
    const target = getTarget();
    target?.clearFind();
    if (!query || !searchable) {
      setResults(null);
      selected.current = null;
      return;
    }
    if (!target) return;
    const remember = () => {
      const match = target.findAnchor();
      selected.current = match ? { query, match } : null;
    };
    const inPlace = { ...searchOptions, incremental: true };
    const previous = selected.current?.query === query ? selected.current.match : null;
    if (previous && target.restoreFind(query, inPlace, previous)) {
      remember();
      return;
    }
    target.find(query, inPlace, "previous");
    if (!previous) {
      remember();
      return;
    }
    // A new attach may not have drawn the earlier output yet: select the same match once it has.
    let unsubscribe = () => {};
    const stopWaiting = () => {
      unsubscribe();
      if (stopRestoring.current === stopWaiting) stopRestoring.current = null;
    };
    unsubscribe = target.onScreenWrite(() => {
      if (!target.restoreFind(query, inPlace, previous)) return;
      stopWaiting();
      remember();
    });
    stopRestoring.current = stopWaiting;
    return stopWaiting;
  }, [open, query, searchable, searchOptions, getTarget, targetKey]);

  const step = useCallback(
    (direction: "next" | "previous") => {
      if (!query || !searchable) return;
      const target = getTarget();
      if (!target) return;
      stopRestoring.current?.();
      target.find(query, searchOptions, direction);
      const match = target.findAnchor();
      selected.current = match ? { query, match } : null;
    },
    [query, searchable, searchOptions, getTarget],
  );

  const close = useCallback(() => {
    setOpen(false);
    setResults(null);
    const target = getTarget();
    target?.clearFind();
    target?.focus();
  }, [getTarget]);

  return {
    open,
    focusRequest,
    query,
    setQuery,
    options,
    setOptions,
    status: terminalFindStatus(query, searchable, results),
    hasMatches: (results?.count ?? 0) > 0,
    next: useCallback(() => step("next"), [step]),
    previous: useCallback(() => step("previous"), [step]),
    openFind,
    close,
  };
}
