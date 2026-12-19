import {
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type RefObject,
} from "react";
import { useElementWidth } from "@/hooks/useElementWidth";
import { MOBILE_BREAKPOINT_PX as MD_BREAKPOINT } from "@/hooks/useIsMobileViewport";
import { keepsDesktopLayout } from "@/lib/desktopAppLayout";
import {
  readPanelSizePreference,
  writePanelSizePreference,
  type PanelSizePreferenceKey,
} from "@/lib/panelSizePreferences";

const MIN_WIDTH_PX = 320;
const MAX_WIDTH_RATIO = 0.8; // 80% of viewport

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
interface WidthStore {
  /**
   * The persisted user choice. It diverges from `current` after a viewport-shrink
   * clamp, so the resize handler can restore the larger choice when space returns
   * without reading localStorage on every resize event.
   */
  preferred: number | null;
  /** The effective (viewport-clamped) width that drives layout. */
  current: number | null;
  listeners: Set<() => void>;
  subscribe: (listener: () => void) => () => void;
  getSnapshot: () => number | null;
}

const widthStores = new Map<PanelSizePreferenceKey, WidthStore>();

function widthStore(key: PanelSizePreferenceKey): WidthStore {
  const existing = widthStores.get(key);
  if (existing) return existing;
  const preferred = readPanelSizePreference(key);
  const store: WidthStore = {
    preferred,
    current: preferred,
    listeners: new Set(),
    subscribe: (listener) => {
      store.listeners.add(listener);
      return () => {
        store.listeners.delete(listener);
      };
    },
    getSnapshot: () => store.current,
  };
  widthStores.set(key, store);
  return store;
}

function persistWidth(key: PanelSizePreferenceKey, value: number | null) {
  widthStore(key).preferred = value;
  writePanelSizePreference(key, value);
}

function setWidthRaw(key: PanelSizePreferenceKey, value: number | null, persist = false) {
  const store = widthStore(key);
  if (value === store.current) return;
  store.current = value;
  if (persist) persistWidth(key, value);
  for (const listener of store.listeners) listener();
}

function setWidth(
  key: PanelSizePreferenceKey,
  next: number | null | ((prev: number | null) => number | null),
  persist = false,
) {
  setWidthRaw(key, typeof next === "function" ? next(widthStore(key).current) : next, persist);
}

/** Snapshot the current width to storage (called once at drag end). */
function persistCurrentWidth(key: PanelSizePreferenceKey) {
  persistWidth(key, widthStore(key).current);
}

function getServerWidthSnapshot(): number | null {
  return null;
}

/** Reset module-level width state from localStorage. Only for tests. */
export function resetSharedWidthStoreForTesting(): void {
  for (const key of new Set<PanelSizePreferenceKey>(["pushPanelWidthPx", ...widthStores.keys()])) {
    widthStore(key).preferred = readPanelSizePreference(key);
    setWidthRaw(key, widthStore(key).preferred);
  }
}

/**
 * Hook for making a right-side panel resizable via mouse drag on its left edge.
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
  const store = widthStore(storageKey);
  const width = useSyncExternalStore(store.subscribe, store.getSnapshot, getServerWidthSnapshot);
  const storageKeyRef = useRef(storageKey);
  storageKeyRef.current = storageKey;
  const dragging = useRef(false);
  const minWidthRef = useRef(minWidthPx);
  minWidthRef.current = minWidthPx;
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

  // Track whether we're on desktop — only apply inline width there.
  const [isDesktop, setIsDesktop] = useState(
    () =>
      typeof window !== "undefined" && (keepsDesktopLayout() || window.innerWidth >= MD_BREAKPOINT),
  );

  useEffect(() => {
    // The desktop app keeps the desktop layout at every window width.
    if (keepsDesktopLayout()) return;
    const mql = window.matchMedia(`(min-width: ${MD_BREAKPOINT}px)`);
    const handler = (e: MediaQueryListEvent) => setIsDesktop(e.matches);
    mql.addEventListener("change", handler);
    return () => mql.removeEventListener("change", handler);
  }, []);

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
      const key = storageKeyRef.current;
      setWidth(key, (prev) => {
        const base = widthStore(key).preferred ?? prev;
        return base !== null ? clampWidth(base, minWidthRef.current) : prev;
      });
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // When the minimum width increases (e.g. comments panel opens), ensure
  // the current shared width is at least the new minimum.
  useEffect(() => {
    if (bounds) return;
    setWidth(storageKey, (prev) => {
      if (prev !== null && prev < minWidthPx) return clampWidth(prev, minWidthPx);
      return prev;
    });
  }, [minWidthPx, storageKey, bounds]);

  // Initialise from viewport on first open (or if never set), respecting the minimum.
  const resolvedWidth = clamp(
    width ??
      bounds?.defaultWidthPx ??
      (typeof window !== "undefined" ? window.innerWidth * (defaultWidthVw / 100) : 600),
  );

  const onMouseDown = useCallback(
    (e: React.MouseEvent) => {
      if (!open || !isDesktop || bounds) return;
      e.preventDefault();
      dragging.current = true;
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
    },
    [open, isDesktop, bounds],
  );

  // Keyboard resize: left/right arrow keys adjust width by 20px.
  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!open || !isDesktop) return;
      const step = 20;
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        setWidth(
          storageKey,
          (prev) => clampRef.current((bounds ? resolvedWidth : (prev ?? resolvedWidth)) + step),
          true,
        );
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        setWidth(
          storageKey,
          (prev) => clampRef.current((bounds ? resolvedWidth : (prev ?? resolvedWidth)) - step),
          true,
        );
      } else if (bounds && (e.key === "Home" || e.key === "End")) {
        e.preventDefault();
        setWidth(storageKey, e.key === "Home" ? minimum : maximum, true);
      }
    },
    [open, isDesktop, resolvedWidth, storageKey, bounds, minimum, maximum],
  );

  const stopPointer = useRef<(() => void) | null>(null);
  const onPointerDown = useCallback(
    (event: React.PointerEvent<HTMLElement>) => {
      if (!bounds || !open || !isDesktop || event.button !== 0 || stopPointer.current) return;
      event.preventDefault();
      event.currentTarget.focus();
      const pointerId = event.pointerId;
      if (!bounds.containerRef.current) return;
      const key = storageKey;
      const previous = widthStore(key).current;
      const cursor = document.body.style.cursor;
      const userSelect = document.body.style.userSelect;
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
      const stop = (persist: boolean) => {
        document.removeEventListener("pointermove", move, true);
        document.removeEventListener("pointerup", release, true);
        document.removeEventListener("pointercancel", cancel, true);
        document.removeEventListener("lostpointercapture", cancel, true);
        window.removeEventListener("blur", blur);
        stopPointer.current = null;
        if (persist) persistCurrentWidth(key);
        else setWidthRaw(key, previous);
        document.body.style.cursor = cursor;
        document.body.style.userSelect = userSelect;
      };
      const move = (e: PointerEvent) => {
        if (e.pointerId !== pointerId) return;
        if (!(e.buttons & 1)) stop(true);
        else {
          const right = bounds.containerRef.current?.getBoundingClientRect().right;
          if (right !== undefined) setWidthRaw(key, clampRef.current(right - e.clientX));
        }
      };
      const release = (e: PointerEvent) => {
        if (e.pointerId === pointerId) stop(true);
      };
      const cancel = (e: PointerEvent) => {
        if (e.pointerId === pointerId) stop(false);
      };
      const blur = () => stop(false);
      stopPointer.current = blur;
      try {
        event.currentTarget.setPointerCapture(pointerId);
      } catch {
        /* Document listeners still follow the pointer. */
      }
      document.addEventListener("pointermove", move, true);
      document.addEventListener("pointerup", release, true);
      document.addEventListener("pointercancel", cancel, true);
      document.addEventListener("lostpointercapture", cancel, true);
      window.addEventListener("blur", blur);
    },
    [bounds, open, isDesktop, storageKey],
  );
  useEffect(() => () => stopPointer.current?.(), [open, isDesktop, storageKey]);

  useEffect(() => {
    function onMouseMove(e: MouseEvent) {
      if (!dragging.current) return;
      // Update the live width only; persisting on every move would fire a
      // synchronous localStorage write per mousemove. We snapshot once on release.
      setWidth(
        storageKeyRef.current,
        clampWidth(window.innerWidth - e.clientX, minWidthRef.current),
      );
    }

    function onMouseUp() {
      if (!dragging.current) return;
      dragging.current = false;
      persistCurrentWidth(storageKeyRef.current);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    }

    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
      // Reset body styles if unmounted mid-drag (e.g. panel closed
      // via Escape while dragging).
      if (dragging.current) {
        dragging.current = false;
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      }
    };
  }, []);

  // On mobile the panel is a fixed full-screen overlay — no inline width.
  const panelWidth = isDesktop ? (open ? resolvedWidth : 0) : undefined;

  return {
    /** Pixel width to apply as an inline style (undefined on mobile). */
    panelWidth,
    /** Props to spread onto the resize handle element. */
    handleProps: {
      onMouseDown,
      onPointerDown,
      onKeyDown,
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
