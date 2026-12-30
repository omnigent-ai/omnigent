import { useCallback, useEffect, useLayoutEffect, useRef, type RefObject } from "react";
import { nearestScrollParent } from "@/lib/scrollParent";

interface SavedPlace {
  item: Element;
  /** The item's top within the scroller's content, which scrolling during the load can't change. */
  contentTop: number;
  scroller: HTMLElement;
  /** Captured for a requested page, so later automatic captures leave it alone. */
  requested: boolean;
}

interface LastScroll {
  scroller: HTMLElement;
  top: number;
  up: boolean;
}

function contentTop(item: Element, scroller: HTMLElement): number {
  return (
    item.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop
  );
}

function shouldKeepPlace(
  scroller: HTMLElement,
  region: HTMLElement,
  lastScroll: LastScroll | null,
) {
  const previous = lastScroll?.scroller === scroller ? lastScroll : null;
  const top = scroller.scrollTop;
  // Scroll position can change before its event is delivered.
  const scrollingUp =
    previous && top !== previous.top ? top < previous.top : (previous?.up ?? false);
  const regionTop = region.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  return top > 0 && (scrollingUp || regionTop < scroller.clientHeight / 3);
}

/** Preserve an item inside an element scroll container; call before fetching earlier items. */
export function useKeepPlaceWhenEarlierLoads(
  listRef: RefObject<HTMLElement | null>,
  oldestKey: unknown,
  regionRef: RefObject<HTMLElement | null> = listRef,
  onAdjusted?: (scroller: HTMLElement) => void,
  /** Clear unused captures after request settlement, following successful layout anchoring. */
  requestPending?: boolean,
  /** Also keep the place when items arrive unrequested, such as live activity above the reader. */
  keepOnEveryChange = false,
): () => void {
  const saved = useRef<SavedPlace | null>(null);
  const lastScroll = useRef<LastScroll | null>(null);
  const capture = useCallback(
    (requested: boolean): SavedPlace | null => {
      const list = listRef.current;
      const region = regionRef.current ?? list;
      const scroller = list && nearestScrollParent(list);
      if (!list || !region || !scroller || !shouldKeepPlace(scroller, region, lastScroll.current))
        return null;
      const viewTop = scroller.getBoundingClientRect().top;
      const item = [...list.children].find(
        (child) => child.getBoundingClientRect().bottom > viewTop,
      );
      // Only an item on screen marks the reader's place.
      if (!item || item.getBoundingClientRect().top >= viewTop + scroller.clientHeight) return null;
      // A reader who can see the start of the list sees unrequested items arrive.
      if (
        !requested &&
        item === list.firstElementChild &&
        item.getBoundingClientRect().top >= viewTop
      )
        return null;
      return { item, contentTop: contentTop(item, scroller), scroller, requested };
    },
    [listRef, regionRef],
  );
  const following = useRef(keepOnEveryChange);
  const recapture = useRef(() => {});
  recapture.current = () => {
    if (following.current && !saved.current?.requested) saved.current = capture(false);
  };
  useEffect(() => {
    // Scroll events don't bubble, so listen while they travel down to the list's scroller.
    const onScroll = (event: Event) => {
      const scroller = event.target;
      const list = listRef.current;
      if (!list || !(scroller instanceof HTMLElement) || !scroller.contains(list)) return;
      const previous = lastScroll.current?.scroller === scroller ? lastScroll.current : null;
      const top = scroller.scrollTop;
      const up = previous && top !== previous.top ? top < previous.top : (previous?.up ?? false);
      lastScroll.current = { scroller, top, up };
      recapture.current();
    };
    document.addEventListener("scroll", onScroll, { capture: true, passive: true });
    return () => document.removeEventListener("scroll", onScroll, { capture: true });
  }, [listRef]);
  const keepPlace = useCallback(() => {
    saved.current = capture(true);
  }, [capture]);
  useLayoutEffect(() => {
    const place = saved.current;
    saved.current = null;
    // Turning following on or off reorders the list; an earlier place no longer applies.
    if (following.current !== keepOnEveryChange) return;
    // A regrouped item, such as a fold of agent notes, is a new element; leave the scroll alone.
    if (!place || !place.item.isConnected) return;
    const list = listRef.current;
    const region = regionRef.current ?? list;
    // The reader may have moved back to the ticket details while the page was pending.
    if (
      !list ||
      !region ||
      !shouldKeepPlace(place.scroller, region, lastScroll.current) ||
      list.getBoundingClientRect().top - place.scroller.getBoundingClientRect().top >=
        place.scroller.clientHeight
    )
      return;
    const previousTop = place.scroller.scrollTop;
    place.scroller.scrollTop += contentTop(place.item, place.scroller) - place.contentTop;
    if (place.scroller.scrollTop !== previousTop) onAdjusted?.(place.scroller);
  }, [oldestKey, onAdjusted, listRef, regionRef, keepOnEveryChange]);
  // Record the place after every commit, ready for whatever the next one adds.
  useLayoutEffect(() => {
    following.current = keepOnEveryChange;
    recapture.current();
  });
  useEffect(() => {
    // A successful prepend restores in the layout effect before a settled request clears it.
    if (requestPending === false && saved.current?.requested) {
      saved.current = null;
      recapture.current();
    }
  }, [requestPending]);
  return keepPlace;
}
