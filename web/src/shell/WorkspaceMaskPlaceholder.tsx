import { forwardRef, useLayoutEffect, useRef, type RefObject } from "react";

import { SuppressBrowserView } from "@/hooks/useSuppressBrowserView";

/**
 * Parks rail focus on the masked panel's placeholder while its contents are
 * skipped, and puts it back when the mask lifts — the outgoing session's file
 * must not keep keyboard focus, and the page body must not catch it after.
 */
export function useMaskFocusPark(
  masked: boolean,
  railRef: RefObject<HTMLElement | null>,
): RefObject<HTMLDivElement | null> {
  const placeholderRef = useRef<HTMLDivElement | null>(null);
  const parkedRef = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    const rail = railRef.current;
    if (masked) {
      const active = document.activeElement;
      if (
        rail !== null &&
        active instanceof HTMLElement &&
        active !== placeholderRef.current &&
        rail.contains(active)
      ) {
        parkedRef.current = active;
        placeholderRef.current?.focus();
      }
      return;
    }
    const parked = parkedRef.current;
    parkedRef.current = null;
    if (parked === null) return;
    const active = document.activeElement;
    const abandoned =
      active === null ||
      active === document.body ||
      (active instanceof HTMLElement && !active.isConnected) ||
      placeholderRef.current?.contains(active) === true;
    if (!abandoned) return; // The user moved focus elsewhere during pending.
    const rendered = (element: Element): boolean =>
      element.checkVisibility?.({ visibilityProperty: true }) !== false;
    if (parked.isConnected && rendered(parked)) {
      parked.focus();
    } else {
      // The parked element left with the outgoing session: land on the tab
      // strip, or the rail itself when there is no strip to catch focus.
      const strip = rail?.querySelector<HTMLElement>(".workspace-tab-strip");
      (strip ?? rail)?.focus();
    }
  }, [masked, railRef]);
  return placeholderRef;
}

/** The placeholder a masked panel shows instead of its skipped contents. */
export const WorkspaceMaskPlaceholder = forwardRef<HTMLDivElement>(function (_props, ref) {
  return (
    <div
      ref={ref}
      role="status"
      aria-busy="true"
      tabIndex={-1}
      className="absolute inset-0 flex items-center justify-center text-muted-foreground focus:outline-none"
    >
      <span className="text-ui">Loading workspace…</span>
      {/* The native browser view paints above the DOM, so it must hide too. */}
      <SuppressBrowserView source="mask" />
    </div>
  );
});
