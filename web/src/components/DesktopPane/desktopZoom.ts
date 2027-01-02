/** A zoomed view of the desktop: `x`/`y` are the viewport's offset into the zoomed render, in px. */
export interface DesktopView {
  zoom: number;
  x: number;
  y: number;
}

export interface Size {
  width: number;
  height: number;
}

export interface Point {
  x: number;
  y: number;
}

export const MIN_ZOOM = 1;
export const MAX_ZOOM = 5;
export const FIT_VIEW: DesktopView = { zoom: MIN_ZOOM, x: 0, y: 0 };

function clampNumber(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

/** Keep one axis of the viewport on the image, centering an image shorter than the viewport. */
function clampOffset(offset: number, viewportLength: number, imageLength: number, zoom: number) {
  const renderLength = viewportLength * zoom;
  const zoomedImage = imageLength * zoom;
  if (zoomedImage <= viewportLength) return (renderLength - viewportLength) / 2;
  const imageStart = (renderLength - zoomedImage) / 2;
  return clampNumber(offset, imageStart, imageStart + zoomedImage - viewportLength);
}

/** Keep the view on the remote screen, which noVNC fits (centered) to the render at `aspect`. */
export function clampView(view: DesktopView, viewport: Size, aspect: number): DesktopView {
  const zoom = clampNumber(view.zoom, MIN_ZOOM, MAX_ZOOM);
  const image =
    aspect >= viewport.width / viewport.height
      ? { width: viewport.width, height: viewport.width / aspect }
      : { width: viewport.height * aspect, height: viewport.height };
  return {
    zoom,
    x: clampOffset(view.x, viewport.width, image.width, zoom),
    y: clampOffset(view.y, viewport.height, image.height, zoom),
  };
}

/** Scale the zoom by `factor`, keeping the point under `anchor` (viewport px) in place. */
export function zoomView(
  view: DesktopView,
  factor: number,
  anchor: Point,
  viewport: Size,
  aspect: number,
): DesktopView {
  const zoom = clampNumber(view.zoom * factor, MIN_ZOOM, MAX_ZOOM);
  const ratio = zoom / view.zoom;
  const x = (view.x + anchor.x) * ratio - anchor.x;
  const y = (view.y + anchor.y) * ratio - anchor.y;
  return clampView({ zoom, x, y }, viewport, aspect);
}

/** Move the render with a drag of (`dx`, `dy`) screen px. */
export function panView(
  view: DesktopView,
  dx: number,
  dy: number,
  viewport: Size,
  aspect: number,
): DesktopView {
  return clampView({ ...view, x: view.x - dx, y: view.y - dy }, viewport, aspect);
}
