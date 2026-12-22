// A pointer drag on a split's divider or corner: it follows the pointer from press to release,
// reports the pointer as percent of the panes' view, and marks the window's divider drag.

import { type PointerEvent, type RefObject, useEffect, useLayoutEffect, useRef } from "react";

import { paneDividerDrag } from "@/shell/paneDividerDrag";
import type { PointerDragEnd } from "@/shell/paneDividerDragEnd";

/** A point as percent of the panes' view, as the layout geometry places dividers. */
export interface ViewPoint {
  left: number;
  top: number;
}

export function usePaneDividerPointer({
  containerRef,
  dragging,
  onStart,
  onMove,
  onCommit,
  onAbort,
}: {
  containerRef: RefObject<HTMLElement | null>;
  /** Whether the layout still has this handle's drag; once it drops it, the pointer goes too. */
  dragging: boolean;
  onStart: () => void;
  onMove: (point: ViewPoint) => void;
  /** The pointer was released: the drag's sizes are saved. */
  onCommit: () => void;
  /** The pointer was taken away mid-drag: its sizes are dropped. */
  onAbort: (reason: PointerDragEnd) => void;
}) {
  // The pointer this handle's drag follows, and the call that stops following it, once.
  const held = useRef<{ element: HTMLElement; pointerId: number } | null>(null);
  const stopFollowing = useRef<(() => void) | null>(null);
  // The latest committed callbacks, for the document's listeners, which outlive the render that
  // added them.
  const latest = useRef({ onMove, onCommit, onAbort });
  useLayoutEffect(() => {
    latest.current = { onMove, onCommit, onAbort };
  });
  const finishDrag = () => {
    held.current = null;
    stopFollowing.current?.();
    stopFollowing.current = null;
  };
  const moveTo = (event: { clientX: number; clientY: number }) => {
    if (!containerRef.current) return;
    const bounds = containerRef.current.getBoundingClientRect();
    if (bounds.width === 0 || bounds.height === 0) return;
    latest.current.onMove({
      left: ((event.clientX - bounds.left) / bounds.width) * 100,
      top: ((event.clientY - bounds.top) / bounds.height) * 100,
    });
  };
  // The drag listens on the document from press to release, so it doesn't depend on the handle's
  // pointer capture, which the macOS app can drop before the release lands elsewhere.
  const follow = (element: HTMLElement, pointerId: number) => {
    const doc = element.ownerDocument;
    const view = doc.defaultView;
    const ours = (event: globalThis.PointerEvent) => event.pointerId === pointerId;
    // Whether the handle's capture ended: the macOS app ends it on a quick release, with a
    // button-up move, before the release lands elsewhere, sometimes without lostpointercapture.
    let captureLost = false;
    const captureEnded = () => captureLost || element.hasPointerCapture?.(pointerId) === false;
    const release = () => {
      finishDrag();
      latest.current.onCommit();
    };
    const lose = (reason: PointerDragEnd) => {
      finishDrag();
      latest.current.onAbort(reason);
    };
    const onMoveEvent = (event: globalThis.PointerEvent) => {
      if (!ours(event)) return;
      if ((event.buttons & 1) !== 0) moveTo(event);
      else if (captureEnded()) release();
      else lose("button-up-move");
    };
    const onUpEvent = (event: globalThis.PointerEvent) => {
      if (ours(event)) release();
    };
    const onLostCaptureEvent = (event: globalThis.PointerEvent) => {
      if (ours(event)) captureLost = true;
    };
    const onCancelEvent = (event: globalThis.PointerEvent) => {
      if (ours(event)) lose("pointer-cancelled");
    };
    // The window losing focus drops the drag whether or not the handle still holds the pointer.
    const onBlur = () => {
      if (element.hasPointerCapture?.(pointerId)) element.releasePointerCapture?.(pointerId);
      lose("window-blur");
    };
    doc.addEventListener("pointermove", onMoveEvent, true);
    doc.addEventListener("pointerup", onUpEvent, true);
    doc.addEventListener("pointercancel", onCancelEvent, true);
    doc.addEventListener("lostpointercapture", onLostCaptureEvent, true);
    view?.addEventListener("blur", onBlur);
    const endDrag = paneDividerDrag.begin();
    stopFollowing.current = () => {
      doc.removeEventListener("pointermove", onMoveEvent, true);
      doc.removeEventListener("pointerup", onUpEvent, true);
      doc.removeEventListener("pointercancel", onCancelEvent, true);
      doc.removeEventListener("lostpointercapture", onLostCaptureEvent, true);
      view?.removeEventListener("blur", onBlur);
      endDrag();
    };
  };
  useEffect(() => finishDrag, []);
  useEffect(() => {
    const pointer = held.current;
    if (dragging || pointer === null) return;
    // The layout ended the drag, as when a pane was maximized: let the pointer go.
    finishDrag();
    if (pointer.element.hasPointerCapture?.(pointer.pointerId)) {
      pointer.element.releasePointerCapture?.(pointer.pointerId);
    }
  }, [dragging]);
  return {
    onPointerDown: (event: PointerEvent<HTMLElement>) => {
      // Only a primary press starts a drag, and a drag stays its own pointer's until that ends it.
      if (event.button !== 0 || held.current !== null) return;
      event.preventDefault();
      // Capture keeps the handle's cursor and hover through the drag; the drag doesn't need it.
      event.currentTarget.setPointerCapture?.(event.pointerId);
      held.current = { element: event.currentTarget, pointerId: event.pointerId };
      follow(event.currentTarget, event.pointerId);
      onStart();
    },
  };
}
