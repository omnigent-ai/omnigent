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

/**
 * Keeps the first visible item of a list where it is on screen when earlier items are added
 * above it. Call the returned function just before loading them.
 *
 * It keeps the place while the reader scrolls up through the list, or has the top of
 * *regionRef* (the list, or a section holding its heading) in the upper third of the view.
 * Otherwise the reader is above the list, for example reading the title after scrolling down
 * or at the very top of the scroller, and sees the list grow below what they're reading.
 *
 * *oldestKey* changes when an earlier page renders.
 */
export function useKeepPlaceWhenEarlierLoads(
  listRef: RefObject<HTMLElement | null>,
  oldestKey: unknown,
  regionRef: RefObject<HTMLElement | null> = listRef,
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
    place.scroller.scrollTop += contentTop(place.item, place.scroller) - place.contentTop;
  }, [oldestKey]);
  return keepPlace;
}
