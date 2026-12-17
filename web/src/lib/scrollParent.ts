/** The closest ancestor that scrolls on its own, or null when none does and the page scrolls. */
export function nearestScrollParent(element: Element): HTMLElement | null {
  for (let node = element.parentElement; node; node = node.parentElement) {
    const overflowY = getComputedStyle(node).overflowY;
    if (overflowY === "auto" || overflowY === "scroll" || overflowY === "overlay") return node;
  }
  return null;
}

/** Centers an element in its scroll container by moving only that container's scrollTop. */
export function scrollToCenterWithin(element: Element, scroller: HTMLElement): void {
  const elementBox = element.getBoundingClientRect();
  const scrollerBox = scroller.getBoundingClientRect();
  const elementTop = elementBox.top - scrollerBox.top - scroller.clientTop + scroller.scrollTop;
  scroller.scrollTop = elementTop - (scroller.clientHeight - elementBox.height) / 2;
}

/** Puts an element at the top of its scroll container, less its scroll-margin-top, moving only it. */
export function scrollToStartWithin(element: Element, scroller: HTMLElement): void {
  const margin = parseFloat(getComputedStyle(element).scrollMarginTop) || 0;
  const offset = element.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  scroller.scrollTop += offset - scroller.clientTop - margin;
}
