import { useRef } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useKeepPlaceWhenEarlierLoads } from "./useKeepPlaceWhenEarlierLoads";

// jsdom has no layout: items are 50 px tall and the list starts 200 px into the scroller.
const LIST_TOP = 200;
const ITEM_HEIGHT = 50;
let keepPlace: () => void = () => {};

function List({ items }: { items: string[] }) {
  const listRef = useRef<HTMLOListElement>(null);
  keepPlace = useKeepPlaceWhenEarlierLoads(listRef, items[0]);
  return (
    <div data-testid="scroller" style={{ overflowY: "auto" }}>
      <ol ref={listRef}>
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ol>
    </div>
  );
}

function scroller(): HTMLElement {
  return screen.getByTestId("scroller");
}

function rect(top: number, height: number): DOMRect {
  return { top, bottom: top + height, height } as DOMRect;
}

beforeEach(() => {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    const scrolled = scroller().scrollTop;
    if (this.dataset.testid === "scroller") return rect(0, 500);
    if (this.tagName === "OL") return rect(LIST_TOP - scrolled, ITEM_HEIGHT * this.children.length);
    const index = [...(this.parentElement?.children ?? [])].indexOf(this);
    return rect(LIST_TOP + index * ITEM_HEIGHT - scrolled, ITEM_HEIGHT);
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function scrollTo(top: number) {
  Object.defineProperty(scroller(), "scrollTop", {
    value: top,
    writable: true,
    configurable: true,
  });
  Object.defineProperty(scroller(), "clientHeight", { value: 500, configurable: true });
}

describe("useKeepPlaceWhenEarlierLoads", () => {
  it("keeps the first visible item in place when earlier items are added above it", () => {
    const view = render(<List items={["d", "e", "f", "g", "h", "i", "j"]} />);
    // Scrolled into the list: "h" (index 4) is the first item fully in view.
    scrollTo(400);
    keepPlace();
    view.rerender(<List items={["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]} />);
    // Three items, 150 px, went in above it, so the view moves down with it.
    expect(scroller().scrollTop).toBe(550);
    expect(screen.getByText("h").getBoundingClientRect().top).toBe(0);
  });

  it("keeps the place when the list's top has just come into view", () => {
    const view = render(<List items={["d", "e", "f", "g", "h", "i", "j"]} />);
    // The list starts 10 px below the top of the view, with "d" first there.
    scrollTo(190);
    keepPlace();
    view.rerender(<List items={["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]} />);
    expect(scroller().scrollTop).toBe(340);
    expect(screen.getByText("d").getBoundingClientRect().top).toBe(10);
  });

  it("lets the list grow while the reader is above it", () => {
    // At the very top, e.g. reading the title when the ticket opens.
    const view = render(<List items={["d", "e", "f"]} />);
    scrollTo(0);
    keepPlace();
    view.rerender(<List items={["a", "b", "c", "d", "e", "f"]} />);
    expect(scroller().scrollTop).toBe(0);
    // Scrolled a little, with the list's top in the lower part of the view.
    scrollTo(20);
    keepPlace();
    view.rerender(<List items={["z", "a", "b", "c", "d", "e", "f"]} />);
    expect(scroller().scrollTop).toBe(20);
  });

  it("leaves the scroll alone when nothing earlier rendered", () => {
    const view = render(<List items={["d", "e", "f", "g", "h", "i", "j"]} />);
    scrollTo(400);
    keepPlace();
    view.rerender(<List items={["d", "e", "f", "g", "h", "i", "j", "k"]} />);
    expect(scroller().scrollTop).toBe(400);
  });
});
