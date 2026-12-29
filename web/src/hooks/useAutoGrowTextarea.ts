import { type RefObject, useLayoutEffect, useRef } from "react";
import {
  isComposerTargetFocused,
  isComposerTextarea,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";

function hasFocusedEndCaret(ta: HTMLTextAreaElement): boolean {
  return (
    isComposerTargetFocused(ta) &&
    ta.selectionStart === ta.selectionEnd &&
    ta.selectionEnd === ta.value.length
  );
}

function maxScrollTop(ta: HTMLTextAreaElement): number {
  return Math.max(0, ta.scrollHeight - ta.clientHeight);
}

/**
 * Cache scrollTop of all ancestor elements up to document.documentElement.
 * When a textarea's height collapses (style.height = "auto"), Gecko/Firefox
 * may adjust or reset scroll positions on scrollable ancestor containers
 * due to scroll anchoring or sudden viewport enlargement. Restoring them
 * after setting the new height prevents layout jumps.
 */
function cacheAncestorScrollTops(el: HTMLElement): () => void {
  const entries: [Element, number][] = [];
  let current = el.parentElement;
  while (current && current instanceof Element) {
    if (current.scrollTop > 0) {
      entries.push([current, current.scrollTop]);
    }
    current = current.parentElement;
  }
  if (
    typeof document !== "undefined" &&
    document.documentElement &&
    document.documentElement.scrollTop > 0
  ) {
    entries.push([document.documentElement, document.documentElement.scrollTop]);
  }

  return () => {
    for (const [node, scrollTop] of entries) {
      const elNode = node as HTMLElement;
      const prevBehavior = elNode.style?.scrollBehavior;
      if (elNode.style) elNode.style.scrollBehavior = "auto";
      node.scrollTop = scrollTop;
      if (elNode.style) elNode.style.scrollBehavior = prevBehavior ?? "";
    }
  };
}

/**
 * Measure ``ta`` and set its height to fit its content, capped at
 * ``maxRows`` rows (after which it scrolls). When ``scrollHeight`` is 0 the
 * element isn't laid out yet (e.g. mid client-side route swap), so the
 * natural height is left untouched rather than collapsed to 0px, which
 * would clip the content/placeholder.
 *
 * Reading the content height requires collapsing to ``auto`` — a one-row box,
 * since these textareas are ``rows={1}`` — when checking for potential height
 * shrinkage (e.g. deletions or non-appending edits). That collapse must not
 * escape the composer. For the one layout it lasts the composer is short, so the
 * transcript's scroll viewport is correspondingly taller, and the browser
 * clamps its ``scrollTop`` against that larger viewport's smaller maximum.
 * Pinning and clipping the wrapper keeps the collapse inside the composer.
 *
 * The textarea's own overflow is pinned for the same window: the collapsed
 * one-row box momentarily overflows its draft, and Gecko paints that overflow
 * as a caret jump (the bounce Firefox/Zen users see on wrapped lines) before
 * the new height lands. Blink suppresses the intermediate paint, so the
 * wrapper pin alone reads as fixed there. Preserve the scroll offsets unless
 * an edit at the end needs to bring the caret back into view.
 *
 * Appending text can only grow the content. Skip the collapse to `height: auto`
 * to avoid Gecko scroll-anchoring jitter during normal typing.
 *
 * Returns the key of the box it sized, or null when the element has no layout yet.
 */
function measureTextarea(
  ta: HTMLTextAreaElement,
  maxRows: number,
  onGrowth?: (px: number) => void,
  edit?: "append" | "replace" | "unchanged",
): string | null {
  // Pinning the wrapper or hiding overflow can already clamp the scroll offset.
  const restoreScrollTop = ta.scrollTop;
  const wrapper = ta.parentElement;
  const wrapperHeight = wrapper?.getBoundingClientRect().height ?? 0;
  // Unchanged text (a maxRows change) keeps the old skip: the content height is the same.
  const collapse = edit !== "append" && edit !== "unchanged";
  // Read before the guard writes below, which would make this read force a layout of its own.
  const restoreAncestorScrollTops = collapse ? cacheAncestorScrollTops(ta) : undefined;
  const restoreHeight = wrapper?.style.height ?? "";
  const restoreOverflow = wrapper?.style.overflow ?? "";
  const pinned = wrapper !== null && wrapperHeight > 0;
  if (pinned) {
    wrapper.style.height = `${wrapperHeight}px`;
    wrapper.style.overflow = "hidden";
  }
  const restoreOverflowY = ta.style.overflowY;
  ta.style.overflowY = "hidden";
  let released = false;
  const releaseGuards = () => {
    if (released) return;
    released = true;
    ta.style.overflowY = restoreOverflowY;
    if (pinned) {
      wrapper.style.height = restoreHeight;
      wrapper.style.overflow = restoreOverflow;
    }
  };
  let growth = 0;
  let sizedBox: string | null = null;
  try {
    if (collapse) ta.style.height = "auto";
    if (ta.scrollHeight > 0) {
      const cs = getComputedStyle(ta);
      const lineHeight = parseFloat(cs.lineHeight);
      const paddingTop = parseFloat(cs.paddingTop);
      const paddingBottom = parseFloat(cs.paddingBottom);
      const maxHeight = lineHeight * maxRows + paddingTop + paddingBottom;
      const height = Math.min(ta.scrollHeight, maxHeight);
      ta.style.height = height + "px";
      // Released before the box is read back, so the next layout is the final
      // one and serves the reads below and the caller's in onGrowth.
      releaseGuards();
      // A resize alone must leave a scrolled-up reader where they were. At 0 with
      // no end caret to follow there is nothing to restore, so skip the read.
      const followEnd = edit !== undefined && edit !== "unchanged" && hasFocusedEndCaret(ta);
      if (restoreScrollTop > 0 || followEnd) {
        const bottom = maxScrollTop(ta);
        ta.scrollTop = followEnd && bottom > 0 ? bottom : Math.min(restoreScrollTop, bottom);
      }
      sizedBox = boxKey(getComputedStyle(ta));
      if (restoreAncestorScrollTops) {
        restoreAncestorScrollTops();
      }
      // Resting height is a single row — or a CSS floor, for a composer that
      // sets one, so its empty height doesn't read as growth.
      const resting = Math.max(
        lineHeight + paddingTop + paddingBottom,
        parseFloat(cs.minHeight) || 0,
      );
      growth = Math.max(0, height - resting);
    }
  } finally {
    // Release both guards before the next layout so the composer resizes once.
    releaseGuards();
  }
  // Reported only after the guards release: a caller re-pinning a sibling
  // viewport (the transcript under a growing composer) must read the
  // post-release geometry — while the wrapper is still pinned, the sibling
  // hasn't shrunk yet and a pin written then is a silent no-op.
  onGrowth?.(growth);
  return sizedBox;
}

/** The box a measure sized: what decides its result besides the draft and the row cap. */
function boxKey(cs: CSSStyleDeclaration): string {
  // Computed sizes ignore ancestor transforms (a dialog's scale-in), unlike the client rect, and
  // read back identically in the observer. Longhands: an engine may serialize shorthands as "".
  // Compared as numbers: jsdom serializes an unset padding as "0" or "0px" depending on its cache.
  return [
    cs.width,
    cs.height,
    cs.paddingTop,
    cs.paddingRight,
    cs.paddingBottom,
    cs.paddingLeft,
    cs.borderTopWidth,
    cs.borderRightWidth,
    cs.borderBottomWidth,
    cs.borderLeftWidth,
  ]
    .map(parseFloat)
    .join(" ");
}

/**
 * Auto-grow a textarea from a single row up to ``maxRows`` rows, then
 * let it scroll. Re-measures on every ``value`` change so the height
 * tracks the content.
 *
 * Shared by the in-session composer (ChatPage's ``Composer``) and the
 * home-page composer (``NewChatLandingScreen``) so their grow behavior
 * stays in lockstep instead of drifting between two copies.
 *
 * A ``ResizeObserver`` re-measures when the element's box changes,
 * covering the case where ``scrollHeight`` reads 0 on mount (e.g. mid
 * client-side route swap, before layout settles).
 *
 * ``onGrowth`` reports how much taller than its resting height the box now is
 * for callers that need to coordinate nearby controls with the resized input.
 */
export function useAutoGrowTextarea(
  ref: RefObject<ComposerTextTarget | null>,
  value: string,
  maxRows = 10,
  onGrowth?: (px: number) => void,
) {
  // Read through a ref so an inline callback doesn't re-subscribe the
  // observer below on every render. Declared first: effects run in order, so
  // this is current before either measuring effect uses it.
  const onGrowthRef = useRef(onGrowth);
  useLayoutEffect(() => {
    onGrowthRef.current = onGrowth;
  });

  const prevValueRef = useRef(value);
  // The textarea last measured, so a newly mounted one is measured exactly once.
  const measuredRef = useRef<HTMLTextAreaElement | null>(null);
  // The box the last measure sized; null when it found no layout.
  const sizedBoxRef = useRef<string | null>(null);

  // Re-measure on content / maxRows change.
  useLayoutEffect(() => {
    // Keep the draft current across editor switches, even when another engine sizes itself.
    const prev = prevValueRef.current;
    prevValueRef.current = value;
    const ta = ref.current;
    if (!ta || !isComposerTextarea(ta)) return;

    // Fresh textareas and placeholders need a full measure even on append.
    const editKind =
      ta !== measuredRef.current
        ? undefined
        : value === prev
          ? "unchanged"
          : prev !== "" && value.startsWith(prev)
            ? "append"
            : "replace";
    measuredRef.current = ta;
    sizedBoxRef.current = measureTextarea(ta, maxRows, onGrowthRef.current, editKind);
  }, [ref, value, maxRows]);

  // One observer per element, so a 0-height mount recovers once layout settles. Newly
  // mounted textareas are measured at once; measureTextarea converges, so this settles.
  // Guarded for environments (jsdom) without ResizeObserver.
  const maxRowsRef = useRef(maxRows);
  useLayoutEffect(() => {
    maxRowsRef.current = maxRows;
  });
  const observedRef = useRef<HTMLTextAreaElement | null>(null);
  const stopObservingRef = useRef<(() => void) | null>(null);
  useLayoutEffect(() => {
    const target = ref.current;
    const ta = target && isComposerTextarea(target) ? target : null;
    if (ta === observedRef.current) return;
    observedRef.current = ta;
    stopObservingRef.current?.();
    stopObservingRef.current = null;
    if (!ta) return;
    const measure = () => {
      sizedBoxRef.current = measureTextarea(ta, maxRowsRef.current, onGrowthRef.current);
    };
    if (ta !== measuredRef.current) {
      measuredRef.current = ta;
      measure();
    }
    // An IME can commit the same text it already previewed, with no value change.
    const onCompositionEnd = () => {
      if (hasFocusedEndCaret(ta)) ta.scrollTop = maxScrollTop(ta);
    };
    ta.addEventListener("compositionend", onCompositionEnd);
    const onResize = () => {
      // A report of the box the last measure sized (the first one after observe(), or
      // the measure's own height write) would measure the same: skip its layouts.
      // Observers run after layout, so reading the box here normally costs nothing.
      if (boxKey(getComputedStyle(ta)) === sizedBoxRef.current) return;
      measure();
    };
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(onResize);
    ro?.observe(ta);
    stopObservingRef.current = () => {
      ta.removeEventListener("compositionend", onCompositionEnd);
      ro?.disconnect();
    };
  });
  useLayoutEffect(
    () => () => {
      stopObservingRef.current?.();
      stopObservingRef.current = null;
      observedRef.current = null;
    },
    [],
  );
}
