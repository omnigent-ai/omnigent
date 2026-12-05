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
  type TerminalFindResults,
} from "./terminalFind";
import type { TerminalSession } from "./TerminalSession";

/** What find needs from a live terminal. */
export type TerminalFindTarget = Pick<
  TerminalSession,
  "find" | "clearFind" | "onFindResults" | "focus"
>;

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
  /**
   * Closes the bar and clears its query and highlights without moving focus, for a connection
   * that dropped or was replaced: its output, and the matches in it, are gone.
   */
  dismiss: () => void;
}

export function useTerminalFind({
  root,
  getTarget,
  targetKey,
  shown,
  background,
}: UseTerminalFindOptions): TerminalFind {
  const [open, setOpen] = useState(false);
  // Read by dismiss, which every connection teardown calls, so a closed find leaves the session alone.
  const openRef = useRef(open);
  openRef.current = open;
  const [focusRequest, setFocusRequest] = useState(0);
  const [query, setQuery] = useState("");
  const [options, setOptions] = useState<FindOptions>(DEFAULT_FIND_OPTIONS);
  const [results, setResults] = useState<TerminalFindResults | null>(null);

  const openFind = useCallback(() => {
    openRef.current = true;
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

  // Each change (query, options, theme, the first connect) searches afresh in place: the selected
  // match stays while it still matches. Only Enter and Shift+Enter move to another one.
  useEffect(() => {
    if (!open) return;
    const target = getTarget();
    target?.clearFind();
    if (!query || !searchable) {
      setResults(null);
      return;
    }
    target?.find(query, { ...searchOptions, incremental: true }, "previous");
  }, [open, query, searchable, searchOptions, getTarget, targetKey]);

  const step = useCallback(
    (direction: "next" | "previous") => {
      if (!query || !searchable) return;
      getTarget()?.find(query, searchOptions, direction);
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

  const dismiss = useCallback(() => {
    if (!openRef.current) return;
    openRef.current = false;
    getTarget()?.clearFind();
    setOpen(false);
    setQuery("");
    setResults(null);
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
    dismiss,
  };
}
