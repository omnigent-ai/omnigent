import type RFB from "@novnc/novnc";
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";

import {
  FIT_VIEW,
  clampView,
  panView,
  zoomView,
  type DesktopView,
  type Point,
  type Size,
} from "./desktopZoom";

const ZOOM_STEP = 1.25;
const XK_SPACE = 0x20;

interface Geometry {
  viewport: Size;
  aspect: number;
  origin: Point;
}

interface GestureDetail {
  type: string;
  clientX: number;
  clientY: number;
  magnitudeX: number;
  magnitudeY: number;
}

type OwnedGesture =
  | { kind: "pinch"; startZoom: number; startDistance: number; anchor: Point }
  | { kind: "pan"; lastX: number; lastY: number };

/**
 * Zoom and pan the desktop inside the pane: pinch or Ctrl+scroll zooms, and while zoomed a
 * two-finger drag or Space+drag pans. Other input still reaches the desktop.
 */
export function useDesktopZoom(
  viewportRef: RefObject<HTMLDivElement | null>,
  rfbRef: RefObject<RFB | null>,
) {
  const [view, setView] = useState<DesktopView>(FIT_VIEW);
  const viewRef = useRef(view);
  const [spaceHeld, setSpaceHeld] = useState(false);

  const geometry = useCallback((): Geometry | null => {
    const viewport = viewportRef.current;
    if (!viewport || viewport.clientWidth === 0 || viewport.clientHeight === 0) return null;
    const size = { width: viewport.clientWidth, height: viewport.clientHeight };
    const canvas = viewport.querySelector("canvas");
    const aspect =
      canvas && canvas.width > 0 && canvas.height > 0
        ? canvas.width / canvas.height
        : size.width / size.height;
    const bounds = viewport.getBoundingClientRect();
    return { viewport: size, aspect, origin: { x: bounds.left, y: bounds.top } };
  }, [viewportRef]);

  const update = useCallback(
    (next: (current: DesktopView, geometry: Geometry) => DesktopView) => {
      const measured = geometry();
      if (!measured) return;
      viewRef.current = next(viewRef.current, measured);
      setView(viewRef.current);
    },
    [geometry],
  );

  const zoomBy = useCallback(
    (factor: number) =>
      update((current, { viewport, aspect }) =>
        zoomView(
          current,
          factor,
          { x: viewport.width / 2, y: viewport.height / 2 },
          viewport,
          aspect,
        ),
      ),
    [update],
  );
  const zoomIn = useCallback(() => zoomBy(ZOOM_STEP), [zoomBy]);
  const zoomOut = useCallback(() => zoomBy(1 / ZOOM_STEP), [zoomBy]);
  const fit = useCallback(() => update(() => FIT_VIEW), [update]);

  // A resized pane (full screen, split) keeps the zoom and the same part of the desktop in view.
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport || typeof ResizeObserver === "undefined") return;
    let last = { width: viewport.clientWidth, height: viewport.clientHeight };
    const observer = new ResizeObserver(() => {
      const previous = last;
      update((current, { viewport: size, aspect }) => {
        last = size;
        const scaleX = previous.width ? size.width / previous.width : 1;
        const scaleY = previous.height ? size.height / previous.height : 1;
        const scaled = { ...current, x: current.x * scaleX, y: current.y * scaleY };
        return clampView(scaled, size, aspect);
      });
    });
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [viewportRef, update]);

  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const zoomed = () => viewRef.current.zoom > 1;
    const space = { held: false, panned: false };
    let gesture: OwnedGesture | null = null;

    const releaseSpace = (tapRemote: boolean) => {
      space.held = false;
      setSpaceHeld(false);
      const session = rfbRef.current;
      if (!tapRemote || !session) return;
      session.sendKey(XK_SPACE, "Space", true);
      session.sendKey(XK_SPACE, "Space", false);
    };

    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey) return;
      event.preventDefault();
      event.stopPropagation();
      const lines = event.deltaMode === WheelEvent.DOM_DELTA_LINE;
      const delta = Math.max(-60, Math.min(60, lines ? event.deltaY * 16 : event.deltaY));
      update((current, { viewport: size, aspect, origin }) => {
        const anchor = { x: event.clientX - origin.x, y: event.clientY - origin.y };
        return zoomView(current, Math.exp(-delta / 120), anchor, size, aspect);
      });
    };

    // Space is held back while zoomed: a drag pans, a plain tap still types a space.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.code !== "Space" || event.ctrlKey || event.metaKey || event.altKey) return;
      if (!space.held && !zoomed()) return;
      event.preventDefault();
      event.stopPropagation();
      if (space.held) return;
      space.held = true;
      space.panned = false;
      setSpaceHeld(true);
    };
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.code !== "Space" || !space.held) return;
      event.preventDefault();
      event.stopPropagation();
      releaseSpace(!space.panned);
    };
    const onBlur = () => {
      if (space.held) releaseSpace(false);
    };

    const onMouseDown = (event: MouseEvent) => {
      if (!space.held || event.button !== 0) return;
      event.preventDefault();
      event.stopPropagation();
      space.panned = true;
      let last = { x: event.clientX, y: event.clientY };
      const onMove = (move: MouseEvent) => {
        move.stopPropagation();
        const dx = move.clientX - last.x;
        const dy = move.clientY - last.y;
        last = { x: move.clientX, y: move.clientY };
        update((current, { viewport: size, aspect }) => panView(current, dx, dy, size, aspect));
      };
      const onUp = (up: MouseEvent) => {
        up.stopPropagation();
        window.removeEventListener("mousemove", onMove, true);
        window.removeEventListener("mouseup", onUp, true);
      };
      window.addEventListener("mousemove", onMove, true);
      window.addEventListener("mouseup", onUp, true);
    };

    // noVNC turns pinch and two-finger drags into remote scrolls; take them first.
    const onGesture = (event: Event) => {
      const detail = (event as CustomEvent<GestureDetail>).detail;
      if (event.type === "gesturestart") {
        if (detail.type === "pinch") {
          const measured = geometry();
          gesture = {
            kind: "pinch",
            startZoom: viewRef.current.zoom,
            startDistance: Math.hypot(detail.magnitudeX, detail.magnitudeY),
            anchor: {
              x: detail.clientX - (measured?.origin.x ?? 0),
              y: detail.clientY - (measured?.origin.y ?? 0),
            },
          };
        } else if (detail.type === "twodrag" && zoomed()) {
          gesture = { kind: "pan", lastX: 0, lastY: 0 };
        } else {
          return;
        }
      }
      const owned = gesture;
      if (!owned) return;
      event.stopPropagation();
      if (event.type === "gestureend") {
        gesture = null;
      } else if (event.type === "gesturemove" && owned.kind === "pinch") {
        const distance = Math.hypot(detail.magnitudeX, detail.magnitudeY);
        if (owned.startDistance <= 0) return;
        const target = (owned.startZoom * distance) / owned.startDistance;
        update((current, { viewport: size, aspect }) =>
          zoomView(current, target / current.zoom, owned.anchor, size, aspect),
        );
      } else if (event.type === "gesturemove" && owned.kind === "pan") {
        const dx = detail.magnitudeX - owned.lastX;
        const dy = detail.magnitudeY - owned.lastY;
        owned.lastX = detail.magnitudeX;
        owned.lastY = detail.magnitudeY;
        update((current, { viewport: size, aspect }) => panView(current, dx, dy, size, aspect));
      }
    };

    viewport.addEventListener("wheel", onWheel, { capture: true, passive: false });
    viewport.addEventListener("keydown", onKeyDown, true);
    viewport.addEventListener("keyup", onKeyUp, true);
    viewport.addEventListener("focusout", onBlur, true);
    viewport.addEventListener("mousedown", onMouseDown, true);
    for (const type of ["gesturestart", "gesturemove", "gestureend"]) {
      viewport.addEventListener(type, onGesture, true);
    }
    return () => {
      viewport.removeEventListener("wheel", onWheel, true);
      viewport.removeEventListener("keydown", onKeyDown, true);
      viewport.removeEventListener("keyup", onKeyUp, true);
      viewport.removeEventListener("focusout", onBlur, true);
      viewport.removeEventListener("mousedown", onMouseDown, true);
      for (const type of ["gesturestart", "gesturemove", "gestureend"]) {
        viewport.removeEventListener(type, onGesture, true);
      }
    };
  }, [viewportRef, rfbRef, geometry, update]);

  return { view, spaceHeld, zoomIn, zoomOut, fit };
}
