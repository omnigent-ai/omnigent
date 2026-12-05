import { useCallback, useEffect, useReducer, useRef, type RefObject } from "react";
import {
  arrowResizeDelta,
  createPersistedWidthStore,
  useResizableWidthSnapshot,
} from "@/hooks/resizableWidthStore";
import { useElementWidth } from "@/hooks/useElementWidth";
import { useInputCapabilities } from "@/hooks/useInputCapabilities";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useResizeDrag } from "@/hooks/useResizeDrag";
import type { PanelSizePreferenceKey } from "@/lib/panelSizePreferences";

const MIN_WIDTH_PX = 320;
const MAX_WIDTH_RATIO = 0.8; // 80% of viewport
const PAINTED_HANDLE_WIDTH_PX = 4;
export const HANDLE_OUTWARD_SLIVER_PX = 6;
export const HANDLE_INWARD_SLIVER_PX = 8;
export const HANDLE_COARSE_GUTTER_PX = 12;
export const HANDLE_FINE_GUTTER_PX = 10;

function handleGutterStyle(isCoarse: boolean): React.CSSProperties {
  const gutter = isCoarse ? HANDLE_COARSE_GUTTER_PX : HANDLE_FINE_GUTTER_PX;
  const inset = (gutter - PAINTED_HANDLE_WIDTH_PX) / 2;
  return {
    touchAction: "none",
    boxSizing: "content-box",
    paddingInlineStart: HANDLE_OUTWARD_SLIVER_PX + inset,
    paddingInlineEnd: HANDLE_INWARD_SLIVER_PX + inset,
    marginInlineStart: -HANDLE_OUTWARD_SLIVER_PX,
    marginInlineEnd: -HANDLE_INWARD_SLIVER_PX,
    backgroundClip: "content-box",
  };
}

/** Clamp a width value to the allowed range for the current viewport. */
function clampWidth(w: number, minPx = MIN_WIDTH_PX): number {
  // No viewport ceiling available off the DOM (SSR / node test env) — this runs
  // during render, so guard before reading `window` to avoid a hard throw.
  if (typeof window === "undefined") return Math.max(minPx, w);
  return Math.max(minPx, Math.min(w, window.innerWidth * MAX_WIDTH_RATIO));
}

// ---------------------------------------------------------------------------
// Shared width stores
// ---------------------------------------------------------------------------
// Every right-side push panel (FileViewer, TerminalsPanel,
// ExecutionLogsPanel, FilesPanelDrawer) reads and writes the same
// width via the `pushPanelWidthPx` store. Without sharing, switching
// between panels would snap the layout back to each panel's
// independent default, which feels like the chat is jumping width
// for no reason. A panel outside that group passes its own storage key.
// `null` means "not yet set — fall back to the caller's default (vw-based)".
// The first drag persists a px value.
type PersistedWidthStore = ReturnType<typeof createPersistedWidthStore>;

const widthStores = new Map<PanelSizePreferenceKey, PersistedWidthStore>();

function widthStoreFor(key: PanelSizePreferenceKey): PersistedWidthStore {
  const existing = widthStores.get(key);
  if (existing) return existing;
  const store = createPersistedWidthStore(key);
  widthStores.set(key, store);
  return store;
}

/** Reset module-level width state from localStorage. Only for tests. */
export function resetSharedWidthStoreForTesting(): void {
  for (const key of new Set<PanelSizePreferenceKey>(["pushPanelWidthPx", ...widthStores.keys()])) {
    widthStoreFor(key).resetForTesting();
  }
}

/**
 * Hook for making a right-side panel resizable via pointer drag on its left edge.
 *
 * On desktop (`≥ md`) the panel width is controlled via an inline style
 * driven by drag state. On mobile (`< md`) the panel is a full-screen
 * overlay — the hook returns `undefined` so no inline width is set.
 *
 * The width is stored at module scope and shared across every caller with
 * the same `storageKey`, so all right-side push panels resize together — the
 * layout stays stable as the user switches between FileViewer / Terminals /
 * Logs / Files.
 *
 * Returns the current pixel width (or undefined on mobile) and a set of
 * props to spread onto the resize handle element.
 */
export function useResizablePanel(
  open: boolean,
  defaultWidthVw = 50,
  minWidthPx = MIN_WIDTH_PX,
  storageKey: PanelSizePreferenceKey = "pushPanelWidthPx",
  bounds?: {
    containerRef: RefObject<HTMLElement | null>;
    minSiblingWidthPx: number;
    maxWidthPx: number;
    defaultWidthPx: number;
    label: string;
  },
) {
  const { anyCoarse } = useInputCapabilities();
  // Desktop layout (`md`+, or any width in the desktop app): only there does
  // the panel take an inline width and a drag handle.
  const mobileViewport = useIsMobileViewport();
  const isDesktop = typeof window !== "undefined" && !mobileViewport;
  const widthStore = widthStoreFor(storageKey);
  const widthStoreRef = useRef(widthStore);
  widthStoreRef.current = widthStore;
  const width = useResizableWidthSnapshot(widthStore);
  const minWidthRef = useRef(minWidthPx);
  minWidthRef.current = minWidthPx;
  const [, bumpViewport] = useReducer((version: number) => version + 1, 0);
  const noContainer = useRef<HTMLElement | null>(null);
  const containerWidth = useElementWidth(bounds?.containerRef ?? noContainer);
  const maximum = bounds
    ? Math.max(
        0,
        Math.min(
          bounds.maxWidthPx,
          Math.max(Math.min(minWidthPx, containerWidth), containerWidth - bounds.minSiblingWidthPx),
        ),
      )
    : typeof window === "undefined"
      ? Infinity
      : window.innerWidth * MAX_WIDTH_RATIO;
  const minimum = bounds ? Math.min(minWidthPx, maximum) : minWidthPx;
  const clamp = (candidate: number) =>
    bounds ? Math.max(minimum, Math.min(candidate, maximum)) : clampWidth(candidate, minWidthPx);
  const boundsRef = useRef(bounds);
  boundsRef.current = bounds;
  const clampRef = useRef(clamp);
  clampRef.current = clamp;

  // Re-clamp the stored width when the viewport resizes so a width
  // that was valid on a wider monitor doesn't push content off-screen
  // after shrinking the browser.
  useEffect(() => {
    function onResize() {
      // Container measurements clamp these panels without overwriting their preference.
      if (boundsRef.current) return;
      // Re-derive the effective width from the persisted preference (not the
      // possibly-already-clamped live value) so widening the viewport restores
      // the user's larger choice instead of sticking at the prior clamp.
      const store = widthStoreRef.current;
      store.set((prev) => {
        const base = store.getPreferred() ?? prev;
        return base !== null ? clampWidth(base, minWidthRef.current) : prev;
      });
      bumpViewport();
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // When the minimum width increases (e.g. comments panel opens), ensure
  // the current shared width is at least the new minimum.
  useEffect(() => {
    if (bounds) return;
    widthStore.set((prev) => {
      if (prev !== null && prev < minWidthPx) return clampWidth(prev, minWidthPx);
      return prev;
    });
  }, [minWidthPx, widthStore, bounds]);

  // Initialise from viewport on first open (or if never set), respecting the minimum.
  const resolvedWidth = clamp(
    width ??
      bounds?.defaultWidthPx ??
      (typeof window !== "undefined" ? window.innerWidth * (defaultWidthVw / 100) : 600),
  );

  // Ends a bounded drag as a release; set from useResizeDrag below.
  const commitResizeDragRef = useRef<() => void>(() => {});
  const resizeDrag = useResizeDrag({
    enabled: open && isDesktop,
    overlay: true,
    onStart: (e: React.PointerEvent<HTMLElement>) => {
      if (boundsRef.current) e.currentTarget.focus();
      widthStore.beginDrag();
    },
    // A bounded panel's store keeps its unclamped preference; the container clamps at render.
    onCancel: () =>
      boundsRef.current
        ? widthStore.rollbackDrag()
        : widthStore.rollbackDrag((w) => clampWidth(w, minWidthRef.current)),
    onCommit: widthStore.persist,
    onMove: useCallback(
      (e: React.PointerEvent<HTMLElement>) => {
        const bounded = boundsRef.current;
        if (!bounded) {
          widthStore.set(clampWidth(window.innerWidth - e.clientX, minWidthRef.current));
          return;
        }
        if (!(e.buttons & 1)) {
          commitResizeDragRef.current();
          return;
        }
        const right = bounded.containerRef.current?.getBoundingClientRect().right;
        if (right !== undefined) widthStore.set(clampRef.current(right - e.clientX));
      },
      [widthStore],
    ),
  });
  commitResizeDragRef.current = resizeDrag.commitDrag;

  // Keyboard resize: left/right arrow keys adjust width by 20px.
  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!open || !isDesktop) return;
      const delta = arrowResizeDelta(e, "ArrowLeft");
      if (delta !== null) {
        widthStore.set(
          (prev) => clampRef.current((bounds ? resolvedWidth : (prev ?? resolvedWidth)) + delta),
          true,
        );
      } else if (bounds && (e.key === "Home" || e.key === "End")) {
        e.preventDefault();
        widthStore.set(e.key === "Home" ? minimum : maximum, true);
      }
    },
    [open, isDesktop, resolvedWidth, widthStore, bounds, minimum, maximum],
  );

  // On mobile the panel is a fixed full-screen overlay — no inline width.
  const panelWidth = isDesktop ? (open ? resolvedWidth : 0) : undefined;

  return {
    /** Pixel width to apply as an inline style (undefined on mobile). */
    panelWidth,
    /** Props to spread onto the resize handle element. */
    handleProps: {
      ...resizeDrag.handleProps,
      onKeyDown,
      style: handleGutterStyle(anyCoarse),
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": bounds?.label ?? "Resize panel",
      "aria-valuemin": Math.round(minimum),
      // Unbounded outside a window, so there is no finite maximum to report. A minimum above the
      // window's maximum wins the clamp, so the reported maximum is raised to match it.
      "aria-valuemax": Number.isFinite(maximum)
        ? Math.round(Math.max(maximum, minimum))
        : undefined,
      "aria-valuenow": Math.round(resolvedWidth),
      tabIndex: 0,
    },
    /** Whether the resize handle should be visible (desktop only). */
    isDesktop,
  };
}
