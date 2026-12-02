import { useCallback, useLayoutEffect, useRef, type RefObject } from "react";
import { nearestScrollParent } from "@/lib/scrollParent";

interface SavedPlace {
  item: Element;
  /** The item's top within the scroller's content, which scrolling during the load can't change. */
  contentTop: number;
  scroller: HTMLElement;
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
 * It leaves the scroll alone while the reader is above the list: at the very top of the
 * scroller, or with the top of *regionRef* (the list, or a section holding its heading) in the
 * lower two-thirds of the view. They see the list grow below what they're reading.
 *
 * *oldestKey* changes when an earlier page renders.
 */
export function useKeepPlaceWhenEarlierLoads(
  listRef: RefObject<HTMLElement | null>,
  oldestKey: unknown,
  regionRef: RefObject<HTMLElement | null> = listRef,
): () => void {
  const saved = useRef<SavedPlace | null>(null);
  const keepPlace = useCallback(() => {
    saved.current = null;
    const list = listRef.current;
    const region = regionRef.current ?? list;
    const scroller = list && nearestScrollParent(list);
    if (!list || !region || !scroller || scroller.scrollTop <= 0) return;
    const viewTop = scroller.getBoundingClientRect().top;
    if (region.getBoundingClientRect().top - viewTop >= scroller.clientHeight / 3) return;
    const item = [...list.children].find((child) => child.getBoundingClientRect().bottom > viewTop);
    if (item) saved.current = { item, contentTop: contentTop(item, scroller), scroller };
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
