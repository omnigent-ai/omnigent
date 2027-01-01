/** Convert a viewport point to the selection-action container's padding box. */
export function getSelectionActionPosition(x: number, y: number, container?: HTMLElement | null) {
  if (!container) return { x, y };
  const bounds = container.getBoundingClientRect();
  const scaleX = bounds.width && container.offsetWidth ? bounds.width / container.offsetWidth : 1;
  const scaleY =
    bounds.height && container.offsetHeight ? bounds.height / container.offsetHeight : 1;
  return {
    x: (x - bounds.left) / scaleX - container.clientLeft + container.scrollLeft,
    y: (y - bounds.top) / scaleY - container.clientTop + container.scrollTop,
  };
}
