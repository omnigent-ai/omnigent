// A vertical minimap of the conversation: one tick per turn (a user message
// and a preview of the reply that followed). Hovering a tick reveals a preview
// box; clicking scrolls the transcript to that user message. The rail scrolls
// independently of the transcript, fades at its top edge to signal there's
// more above, and pages in older history when scrolled near that top.

import {
  type CSSProperties,
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { defaultRangeExtractor, useVirtualizer } from "@tanstack/react-virtual";
import { cn } from "@/lib/utils";
import { scrollToUserMessage } from "@/hooks/useUserMessageNav";
import { useChatStore } from "@/store/chatStore";

/** One rail tick: a user turn plus a preview of the reply it drew. */
export interface Turn {
  /** The user bubble's itemId — the transcript scroll anchor. */
  itemId: string;
  /** The user message text, for the hover preview's heading. */
  userText: string;
  /** Leading text of the assistant reply, for the hover preview's body. */
  responsePreview: string;
}

// Rail scrollTop below which we treat the user as "near the top" and page in
// older history — mirrors HistoryAutoLoader's transcript threshold.
const FETCH_TOP_PX = 40;

// Width of the top/bottom fade ramps, in px. Single source of truth: fed to
// the CSS mask via the --turn-rail-fade variable AND used as the usable-edge
// inset in the thumb-tracking math below, so the mask and the math stay in
// lockstep.
const FADE = 32;

export const TurnRail = memo(function TurnRail({
  turns,
  hasMoreHistory,
  loadingMoreHistory,
  ensureItemVisible,
  activeTurnId = null,
}: {
  turns: readonly Turn[];
  hasMoreHistory: boolean;
  loadingMoreHistory: boolean;
  // From the virtualized transcript: pulls a windowed-out turn into the DOM
  // before a tick click centers on it. Omitted in tests / non-virtualized use.
  ensureItemVisible?: (id: string) => boolean;
  // The user turn owning the viewport midpoint, computed by the transcript from
  // the virtualizer's model (all items, not just the windowed DOM). The rail no
  // longer scans anchor rects itself — that broke for windowed-out turns.
  activeTurnId?: string | null;
}) {
  const flashUserMessage = useChatStore((s) => s.flashUserMessage);
  const railRef = useRef<HTMLDivElement | null>(null);
  const tickMeasureRef = useRef<HTMLDivElement | null>(null);
  const tickRefs = useRef(new Map<string, HTMLButtonElement>());
  // True while the pointer is over the rail, i.e. the user is browsing ticks.
  // Suppresses the thumb-tracking auto-scroll so a history fetch (or any other
  // `turns` change) can't yank the rail back to the transcript's active tick
  // while the user is scrolling it.
  const interactingRef = useRef(false);
  // Cursor position at which we last accepted a hover. Scrolling drags ticks
  // under a stationary cursor, firing onMouseEnter on each — but the cursor
  // itself hasn't moved. Comparing against this lets us tell a real hover
  // (cursor moved) from a scroll-induced one (same position), independent of
  // whether the browser fires mouseenter before or after the scroll event.
  const hoverPointRef = useRef({ x: -1, y: -1 });
  // Last pointer position over the rail, used to pick the settle tick. Starts
  // off-screen so a settle before any pointermove resolves to no element.
  const pointerRef = useRef({ x: -1, y: -1 });
  // The turn whose content region contains the viewport's vertical midpoint —
  // computed by the transcript from the virtualizer's model and passed in, so
  // it resolves correctly for turns whose rows are windowed out (which a
  // DOM-anchor scan here would miss). Exactly one tick reads as active (black)
  // when the user isn't hovering.
  const activeId = activeTurnId;
  const hasRail = turns.length >= 2;
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  // Vertical center of the hovered tick within the rail's own coordinate
  // space, so the (rail-relative) preview box tracks it as the rail scrolls.
  const [previewTop, setPreviewTop] = useState(0);
  // Re-arm active-tick correction after pointer interaction suppresses it.
  const [correctionNonce, setCorrectionNonce] = useState(0);
  const [focusedId, setFocusedId] = useState<string | null>(null);
  const pendingFocusRef = useRef<string | null>(null);
  const turnIndices = useMemo(
    () => new Map(turns.map((turn, index) => [turn.itemId, index])),
    [turns],
  );
  // Prepending history changes tick IDs and re-arms correction;
  // response-preview churn does not.
  const turnIdsKey = turns.map((turn) => turn.itemId).join("\u0000");
  const activeIndex = activeId === null ? -1 : (turnIndices.get(activeId) ?? -1);
  const focusedIndex = focusedId === null ? -1 : (turnIndices.get(focusedId) ?? -1);
  const rangeExtractor = useCallback(
    (range: Parameters<typeof defaultRangeExtractor>[0]) =>
      [...new Set([...defaultRangeExtractor(range), activeIndex, focusedIndex])]
        .filter((index) => index >= 0 && index < range.count)
        .sort((a, b) => a - b),
    [activeIndex, focusedIndex],
  );
  const getItemKey = useCallback((index: number) => turns[index]!.itemId, [turns]);
  const [tickSize, setTickSize] = useState(8);
  const virtualizer = useVirtualizer({
    count: turns.length,
    getScrollElement: () => railRef.current,
    getItemKey,
    estimateSize: () => tickSize,
    paddingStart: tickSize * 3,
    paddingEnd: tickSize * 3,
    scrollPaddingStart: FADE,
    scrollPaddingEnd: FADE,
    overscan: 8,
    initialRect: { width: 20, height: 288 },
    anchorTo: "end",
    rangeExtractor,
  });
  const virtualTicks = virtualizer.getVirtualItems();
  const visibleRange = virtualizer.range;

  // Measure the same height as the ticks without pinning an off-screen button.
  useEffect(() => {
    const measure = tickMeasureRef.current;
    if (!measure) return;
    const observer = new ResizeObserver(([entry]) => {
      const height = entry?.borderBoxSize?.[0]?.blockSize ?? measure.offsetHeight;
      if (height > 0) setTickSize(height);
    });
    observer.observe(measure);
    return () => observer.disconnect();
  }, [hasRail]);

  useLayoutEffect(() => {
    const id = pendingFocusRef.current;
    const tick = id ? tickRefs.current.get(id) : null;
    if (!tick) return;
    pendingFocusRef.current = null;
    tick.focus({ preventScroll: true });
  }, [virtualTicks, focusedId]);

  // Keep the active tick reachable in the rail's own viewport as the transcript
  // scrolls. Observer rects arrive post-layout, avoiding forced synchronous
  // layout reads when a conversation mounts a new set of ticks.
  useEffect(() => {
    const rail = railRef.current;
    if (!rail || !activeId) return;
    // Don't fight the user: while they're browsing the rail (pointer over it),
    // a `turns` change from history loading must not snap the
    // rail back to the transcript's active tick.
    const focusedTick = focusedId ? tickRefs.current.get(focusedId) : null;
    if (interactingRef.current || focusedTick?.matches(":focus-visible")) return;
    const tick = tickRefs.current.get(activeId);
    if (!tick) return;
    let cancelled = false;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (cancelled || !entry?.rootBounds || interactingRef.current) return;
        observer.disconnect();
        const usableTop = entry.rootBounds.top + FADE;
        const usableBottom = entry.rootBounds.bottom - FADE;
        const delta =
          entry.boundingClientRect.top < usableTop
            ? entry.boundingClientRect.top - usableTop
            : entry.boundingClientRect.bottom > usableBottom
              ? entry.boundingClientRect.bottom - usableBottom
              : 0;
        if (Math.abs(delta) >= 1) rail.scrollBy({ top: delta, behavior: "smooth" });
      },
      { root: rail, threshold: 1 },
    );
    observer.observe(tick);
    return () => {
      cancelled = true;
      observer.disconnect();
    };
  }, [activeId, turnIdsKey, correctionNonce, focusedId, focusedIndex, hasRail]);

  // Page in older history when the rail nears its own top. Two triggers:
  //  - scroll: fires when the ticks overflow the box and the user scrolls up.
  //  - wheel: an upward wheel gesture near the top ALSO fetches, even when the
  //    ticks don't overflow (a box that fits its content emits no scroll event,
  //    so without this the rail would be a dead zone — the reported bug). New
  //    ticks prepend under the fade.
  useEffect(() => {
    const rail = railRef.current;
    if (!rail) return;
    const fetchOlder = () => {
      if (rail.scrollTop < FETCH_TOP_PX && hasMoreHistory && !loadingMoreHistory) {
        void useChatStore.getState().loadMoreHistory();
      }
    };
    const onWheel = (e: WheelEvent) => {
      if (e.deltaY < 0) fetchOlder();
    };
    let previousTop = rail.scrollTop;
    const onScroll = () => {
      const scrollingUp = rail.scrollTop < previousTop;
      previousTop = rail.scrollTop;
      // Active-tick tracking scrolls the rail without a reader gesture.
      const readerInRail = interactingRef.current || rail.contains(document.activeElement);
      if (scrollingUp && readerInRail) fetchOlder();
    };
    rail.addEventListener("scroll", onScroll, { passive: true });
    rail.addEventListener("wheel", onWheel, { passive: true });
    return () => {
      rail.removeEventListener("scroll", onScroll);
      rail.removeEventListener("wheel", onWheel);
    };
  }, [hasMoreHistory, loadingMoreHistory, hasRail]);

  const handleHover = useCallback((itemId: string) => {
    const rail = railRef.current;
    const tick = tickRefs.current.get(itemId);
    if (rail && tick) {
      const tickRect = tick.getBoundingClientRect();
      setPreviewTop(tickRect.top - rail.getBoundingClientRect().top + tickRect.height / 2);
    }
    setHoveredId(itemId);
  }, []);

  const clearHover = useCallback(() => {
    const focused = document.activeElement;
    const keyboardFocusedId =
      focused instanceof HTMLButtonElement &&
      railRef.current?.contains(focused) &&
      focused.matches(":focus-visible")
        ? focused.dataset.turnTick
        : undefined;
    setHoveredId((current) => (current === keyboardFocusedId ? current : null));
  }, []);

  // onMouseEnter handler for a tick. Ignores the enter events a scroll causes
  // by dragging ticks under a stationary cursor: the cursor position hasn't
  // moved since the last accepted hover, so only accept enters where it has.
  // The scroll-end handler settles onto the tick actually under the cursor.
  const handleTickEnter = useCallback(
    (itemId: string, x: number, y: number) => {
      if (x === hoverPointRef.current.x && y === hoverPointRef.current.y) return;
      hoverPointRef.current = { x, y };
      handleHover(itemId);
    },
    [handleHover],
  );

  useEffect(() => {
    if (!hoveredId) return;
    const index = turnIndices.get(hoveredId);
    if (
      index === undefined ||
      !visibleRange ||
      index < visibleRange.startIndex ||
      index > visibleRange.endIndex
    ) {
      clearHover();
    }
  }, [clearHover, hoveredId, turnIndices, visibleRange]);

  // Keep previewTop glued to the hovered tick while the rail scrolls under a
  // stationary pointer — thumb-tracking can smooth-scroll the rail without a
  // mouseenter, which would otherwise leave the preview box detached until the
  // next hover.
  useEffect(() => {
    const rail = railRef.current;
    if (!rail || !hoveredId) return;
    const reposition = () => {
      const tick = tickRefs.current.get(hoveredId);
      if (tick) {
        const tickRect = tick.getBoundingClientRect();
        setPreviewTop(tickRect.top - rail.getBoundingClientRect().top + tickRect.height / 2);
      }
    };
    rail.addEventListener("scroll", reposition, { passive: true });
    return () => rail.removeEventListener("scroll", reposition);
  }, [hoveredId, hasRail]);

  // Once the rail comes to rest after a scroll, adopt the tick now under the
  // cursor as the preview. The mouseenter storm during the scroll is ignored
  // (cursor stationary), so without this settle the preview would stay stuck on
  // the pre-scroll tick. Debounced: each scroll event pushes the settle out, so
  // it fires once the rail stops.
  useEffect(() => {
    const rail = railRef.current;
    if (!rail) return;
    let settle = 0;
    const onScroll = () => {
      window.clearTimeout(settle);
      settle = window.setTimeout(() => {
        // Don't re-hover after the pointer has left the rail.
        if (!interactingRef.current) return;
        // Pick the tick now under the last pointer position and preview it.
        const el = document.elementFromPoint(pointerRef.current.x, pointerRef.current.y);
        const button = el?.closest<HTMLButtonElement>("[data-turn-tick]");
        const itemId = button?.dataset.turnTick;
        if (itemId && tickRefs.current.has(itemId)) handleHover(itemId);
        else clearHover();
      }, 120);
    };
    const onPointerMove = (e: PointerEvent) => {
      pointerRef.current = { x: e.clientX, y: e.clientY };
    };
    rail.addEventListener("scroll", onScroll, { passive: true });
    rail.addEventListener("pointermove", onPointerMove, { passive: true });
    return () => {
      window.clearTimeout(settle);
      rail.removeEventListener("scroll", onScroll);
      rail.removeEventListener("pointermove", onPointerMove);
    };
  }, [clearHover, handleHover, hasRail]);

  const hovered = hoveredId ? turns.find((t) => t.itemId === hoveredId) : undefined;

  // A single-turn (or empty) conversation has nothing to navigate.
  if (!hasRail) return null;

  return (
    <div
      // Vertically centered on the left edge (not full-height) so a short run
      // of ticks sits mid-page rather than clustering at the top. The row is
      // wide enough for the ticks; the preview box overflows to the right.
      // Hidden on mobile (max-md:hidden): the rail is a hover minimap and
      // touch has no hover.
      className="pointer-events-none absolute left-0 top-1/2 z-40 flex w-6 -translate-y-1/2 items-center max-md:hidden"
      onMouseLeave={() => {
        interactingRef.current = false;
        clearHover();
        setCorrectionNonce((nonce) => nonce + 1);
      }}
    >
      <div
        ref={railRef}
        onMouseEnter={() => {
          interactingRef.current = true;
        }}
        // Feed FADE to the CSS mask so the ramp width and the thumb-tracking
        // math share one constant.
        style={{ "--turn-rail-fade": `${FADE}px` } as CSSProperties}
        // The virtualizer's padding preserves the top and bottom breathing room.
        className="turn-rail-fade pointer-events-auto flex max-h-72 flex-col items-start overflow-y-auto pl-2 [overflow-anchor:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        <div className="relative w-5 shrink-0" style={{ height: virtualizer.getTotalSize() }}>
          <div
            ref={tickMeasureRef}
            aria-hidden="true"
            className="pointer-events-none invisible absolute h-2"
          />
          {virtualTicks.map((virtualTick) => {
            const turn = turns[virtualTick.index]!;
            const isHovered = turn.itemId === hoveredId;
            // Black when it's the tick you're hovering, or — with no hover — when
            // it owns the viewport midpoint. Hovering isolates black to one tick.
            const black = hoveredId ? isHovered : activeId === turn.itemId;
            return (
              <button
                key={turn.itemId}
                type="button"
                data-turn-tick={turn.itemId}
                data-index={virtualTick.index}
                ref={(node) => {
                  if (node) tickRefs.current.set(turn.itemId, node);
                  else tickRefs.current.delete(turn.itemId);
                }}
                style={{ top: virtualTick.start }}
                onMouseEnter={(e) => handleTickEnter(turn.itemId, e.clientX, e.clientY)}
                onFocus={() => {
                  setFocusedId(turn.itemId);
                  handleHover(turn.itemId);
                }}
                onBlur={() => {
                  setFocusedId((cur) => (cur === turn.itemId ? null : cur));
                  setHoveredId((cur) => (cur === turn.itemId ? null : cur));
                }}
                onKeyDown={(event) => {
                  if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) return;
                  const nextIndex = virtualTick.index + (event.shiftKey ? -1 : 1);
                  const next = turns[nextIndex];
                  if (!next) return;
                  event.preventDefault();
                  pendingFocusRef.current = next.itemId;
                  setFocusedId(next.itemId);
                  virtualizer.scrollToIndex(nextIndex, { align: "auto" });
                }}
                onClick={() =>
                  scrollToUserMessage(turn.itemId, flashUserMessage, ensureItemVisible)
                }
                aria-label={`Jump to: ${turn.userText.slice(0, 80) || "message"}`}
                // Full-pitch hit area matches hover; left anchoring widens the dash rightward.
                className="group absolute flex h-2 w-5 shrink-0 cursor-pointer items-center justify-start"
              >
                {/* Dash: subtle by default; black for on-screen turns (or the
                  hovered one); wider only on hover. Transitions keep the color
                  shift and the hover widen smooth. */}
                <span
                  className={cn(
                    "h-0.5 rounded-full transition-all duration-150",
                    isHovered ? "w-4" : "w-[7px]",
                    black
                      ? "bg-foreground"
                      : "bg-muted-foreground/40 group-hover:bg-muted-foreground/70",
                  )}
                />
              </button>
            );
          })}
        </div>
      </div>

      {/* One persistent preview box: only its content and vertical position
          change between ticks, so hovering across ticks reads as a single box
          gliding + swapping text rather than many boxes popping in and out. */}
      <div
        aria-hidden={!hovered}
        style={{ top: previewTop }}
        className={cn(
          // Explicit width (not just max-w): the box is absolutely positioned
          // inside the narrow w-6 rail column, so without a set width it
          // shrink-wraps to a few words per line. w-80 lets it fill out and
          // preview more content; max-w caps it on small viewports.
          "menu-surface pointer-events-none absolute left-7 w-80 max-w-[calc(100vw-4rem)] -translate-y-1/2 rounded-xl border border-border/60 bg-background px-3 py-2 shadow-tooltip transition-[opacity,top] duration-150",
          hovered ? "opacity-100" : "opacity-0",
        )}
      >
        {hovered && (
          <>
            <p className="line-clamp-2 text-sm font-medium text-foreground">
              {hovered.userText || "(no text)"}
            </p>
            {hovered.responsePreview && (
              <p className="mt-1 line-clamp-3 text-sm text-muted-foreground">
                {hovered.responsePreview}
              </p>
            )}
          </>
        )}
      </div>
    </div>
  );
});
