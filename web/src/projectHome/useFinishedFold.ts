// Folding a board's end stages into one Finished control, shared by the stage columns and
// the grouped lanes so both keep the same open or folded choice.

import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import type { FactoryStage } from "@/lib/factoryApi";

export interface FinishedFold {
  /** Someone opened Finished; the end stages stay open with it, however narrow the board. */
  expanded: boolean;
  /** The end stages show as one Finished control. */
  folded: boolean;
  /** Opens Finished, then focuses the control that folds it again. */
  open: () => void;
  /**
   * The fold control for *stage*: the first end stage's, while there's more than one. It folds
   * Finished, then focuses the control that opens it.
   */
  foldControlFor: (stage: FactoryStage) => (() => void) | undefined;
  /** Holds both controls, so focus can follow from one to the other. */
  scope: RefObject<HTMLDivElement | null>;
}

/**
 * Whether *ends* fold into Finished. A search shows every end stage, as does *holdOpen*
 * (a drag, say) without changing whether someone opened Finished.
 */
export function useFinishedFold({
  ends,
  searching,
  holdOpen = false,
}: {
  ends: readonly FactoryStage[];
  searching: boolean;
  holdOpen?: boolean;
}): FinishedFold {
  const [expanded, setExpanded] = useState(false);
  const scope = useRef<HTMLDivElement>(null);
  // The control a person used unmounts, so focus follows to the one that replaces it.
  const refocus = useRef(false);
  useEffect(() => {
    if (!refocus.current) return;
    refocus.current = false;
    const control = expanded ? "[data-fold-finished]" : "[data-open-finished]";
    scope.current?.querySelector<HTMLElement>(control)?.focus();
  }, [expanded]);
  const foldable = ends.length > 1 && !searching;
  const toggle = useCallback((next: boolean) => {
    refocus.current = true;
    setExpanded(next);
  }, []);
  const close = useCallback(() => toggle(false), [toggle]);
  return {
    expanded,
    folded: foldable && !expanded && !holdOpen,
    open: () => toggle(true),
    foldControlFor: (stage) => (foldable && stage === ends[0] ? close : undefined),
    scope,
  };
}
