import { useCallback, useEffect, useLayoutEffect, useRef, type RefObject } from "react";
import { nearestScrollParent } from "@/lib/scrollParent";

interface SavedPlace {
  item: Element;
  /** The item's top within the scroller's content, which scrolling during the load can't change. */
  contentTop: number;
  scroller: HTMLElement;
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

/** Preserve an item inside an element scroll container; call before fetching earlier items. */
export function useKeepPlaceWhenEarlierLoads(
  listRef: RefObject<HTMLElement | null>,
  oldestKey: unknown,
  regionRef: RefObject<HTMLElement | null> = listRef,
  onAdjusted?: (scroller: HTMLElement) => void,
  /** Clear unused captures after request settlement, following successful layout anchoring. */
  requestPending?: boolean,
): () => void {
  const saved = useRef<SavedPlace | null>(null);
  const lastScroll = useRef<LastScroll | null>(null);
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
    };
    document.addEventListener("scroll", onScroll, { capture: true, passive: true });
    return () => document.removeEventListener("scroll", onScroll, { capture: true });
  }, [listRef]);
  const keepPlace = useCallback(() => {
    saved.current = null;
    const list = listRef.current;
    const region = regionRef.current ?? list;
    const scroller = list && nearestScrollParent(list);
    if (!list || !region || !scroller || scroller.scrollTop <= 0) return;
    const viewTop = scroller.getBoundingClientRect().top;
    const scrollingUp = lastScroll.current?.scroller === scroller && lastScroll.current.up;
    const regionTop = region.getBoundingClientRect().top - viewTop;
    if (!scrollingUp && regionTop >= scroller.clientHeight / 3) return;
    const item = [...list.children].find((child) => child.getBoundingClientRect().bottom > viewTop);
    // Only an item on screen marks the reader's place.
    if (!item || item.getBoundingClientRect().top >= viewTop + scroller.clientHeight) return;
    saved.current = { item, contentTop: contentTop(item, scroller), scroller };
  }, [listRef, regionRef]);
  useLayoutEffect(() => {
    const place = saved.current;
    saved.current = null;
    // A regrouped item, such as a fold of agent notes, is a new element; leave the scroll alone.
    if (!place || !place.item.isConnected) return;
    const list = listRef.current;
    // The reader may have moved back to the ticket details while the page was pending.
    if (
      place.scroller.scrollTop <= 0 ||
      !list ||
      list.getBoundingClientRect().top - place.scroller.getBoundingClientRect().top >=
        place.scroller.clientHeight
    )
      return;
    const previousTop = place.scroller.scrollTop;
    place.scroller.scrollTop += contentTop(place.item, place.scroller) - place.contentTop;
    if (place.scroller.scrollTop !== previousTop) onAdjusted?.(place.scroller);
  }, [oldestKey, onAdjusted, listRef]);
  useEffect(() => {
    // A successful prepend restores in the layout effect before a settled request clears it.
    if (requestPending === false) saved.current = null;
  }, [requestPending]);
  return keepPlace;
}
