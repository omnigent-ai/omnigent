import { useRef } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useKeepPlaceWhenEarlierLoads } from "./useKeepPlaceWhenEarlierLoads";

// jsdom has no layout: items are 50 px tall and the list starts 200 px into the scroller,
// unless a test moves it.
const ITEM_HEIGHT = 50;
let listTop = 200;
let keepPlace: () => void = () => {};

function List({
  items,
  heading = false,
  pending,
  follow,
}: {
  items: string[];
  heading?: boolean;
  pending?: boolean;
  follow?: boolean;
}) {
  const listRef = useRef<HTMLOListElement>(null);
  const regionRef = useRef<HTMLElement>(null);
  keepPlace = useKeepPlaceWhenEarlierLoads(
    listRef,
    items[0],
    heading ? regionRef : listRef,
    undefined,
    pending,
    follow,
  );
  return (
    <div data-testid="scroller" style={{ overflowY: "auto" }}>
      <section ref={regionRef}>
        {heading && <h3>Activity</h3>}
        <ol ref={listRef}>
          {items.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ol>
      </section>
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
  listTop = 200;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    const scrolled = scroller().scrollTop;
    if (this.dataset.testid === "scroller") return rect(0, 500);
    if (this.tagName === "SECTION") return rect(listTop - 100 - scrolled, 500);
    if (this.tagName === "OL") return rect(listTop - scrolled, ITEM_HEIGHT * this.children.length);
    const index = [...(this.parentElement?.children ?? [])].indexOf(this);
    return rect(listTop + index * ITEM_HEIGHT - scrolled, ITEM_HEIGHT);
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

/** Scrolls the way a reader does, with the scroll events that report it. */
function readerScrollsTo(top: number) {
  scrollTo(top);
  fireEvent.scroll(scroller());
}

describe("useKeepPlaceWhenEarlierLoads", () => {
  it.each([
    { scrolls: [0], top: 0 },
    { scrolls: [100], top: 100 },
    { scrolls: [150], top: 150 },
    { scrolls: [100, 300], top: 300 },
    { scrolls: [100], top: 300 },
  ])(
    "leaves readers above activity alone when a pending prepend arrives after $scrolls at $top",
    ({ scrolls, top }) => {
      listTop = 700;
      const view = render(<List heading items={["d", "e", "f", "g", "h", "i", "j"]} />);
      readerScrollsTo(900);
      keepPlace();
      scrolls.forEach(readerScrollsTo);
      scrollTo(top);
      view.rerender(<List heading items={["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]} />);
      expect(scroller().scrollTop).toBe(top);
    },
  );

  it("discards a settled request's unused anchor before an unrelated prepend", () => {
    const items = ["d", "e", "f", "g", "h", "i", "j"];
    const view = render(<List items={items} pending={false} />);
    readerScrollsTo(400);
    keepPlace();
    view.rerender(<List items={items} pending />);
    view.rerender(<List items={items} pending={false} />);
    view.rerender(<List items={["a", "b", "c", ...items]} pending={false} />);
    expect(scroller().scrollTop).toBe(400);
  });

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
    readerScrollsTo(0);
    keepPlace();
    view.rerender(<List items={["a", "b", "c", "d", "e", "f"]} />);
    expect(scroller().scrollTop).toBe(0);
    // Scrolled down a little, with the list's top in the lower part of the view.
    readerScrollsTo(20);
    keepPlace();
    view.rerender(<List items={["z", "a", "b", "c", "d", "e", "f"]} />);
    expect(scroller().scrollTop).toBe(20);
  });

  it.each([false, true])(
    "keeps the place while scrolling up (capture before scroll=%s)",
    (captureBeforeScroll) => {
      const view = render(<List items={["d", "e", "f", "g", "h", "i", "j"]} />);
      readerScrollsTo(400);
      if (captureBeforeScroll) keepPlace();
      // One long step up leaves the list's top 180 px down a 500 px view, below its upper third.
      readerScrollsTo(20);
      if (!captureBeforeScroll) keepPlace();
      view.rerender(<List items={["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]} />);
      expect(scroller().scrollTop).toBe(170);
      expect(screen.getByText("d").getBoundingClientRect().top).toBe(180);
    },
  );

  it("leaves the scroll alone while the list is still below the view", () => {
    listTop = 700;
    const view = render(<List items={["d", "e", "f"]} />);
    readerScrollsTo(150);
    readerScrollsTo(100);
    keepPlace();
    view.rerender(<List items={["a", "b", "c", "d", "e", "f"]} />);
    expect(scroller().scrollTop).toBe(100);
  });

  it("leaves the scroll alone when nothing earlier rendered", () => {
    const view = render(<List items={["d", "e", "f", "g", "h", "i", "j"]} />);
    scrollTo(400);
    keepPlace();
    view.rerender(<List items={["d", "e", "f", "g", "h", "i", "j", "k"]} />);
    expect(scroller().scrollTop).toBe(400);
  });

  describe("when items can arrive unrequested", () => {
    const newest = ["j", "i", "h", "g", "f", "e", "d"];

    it("keeps a reader's place in earlier items when new ones arrive above", () => {
      const view = render(<List follow items={newest} pending={false} />);
      readerScrollsTo(400);
      // An unrelated update between the scroll and the arrival records the place again.
      view.rerender(<List follow items={newest} pending />);
      view.rerender(<List follow items={newest} pending={false} />);
      view.rerender(<List follow items={["l", "k", ...newest]} pending={false} />);
      expect(scroller().scrollTop).toBe(500);
      expect(screen.getByText("f").getBoundingClientRect().top).toBe(0);
    });

    it("lets new items appear while the reader can see the start of the list", () => {
      const view = render(<List follow items={newest} />);
      readerScrollsTo(190);
      view.rerender(<List follow items={["k", ...newest]} />);
      expect(scroller().scrollTop).toBe(190);
    });

    it("keeps a requested page's place at the start of the list", () => {
      const view = render(<List follow items={newest} pending />);
      readerScrollsTo(190);
      keepPlace();
      view.rerender(<List follow items={newest} pending />);
      view.rerender(<List follow items={["l", "k", ...newest]} pending />);
      expect(scroller().scrollTop).toBe(290);
    });

    it("finds the reader's place in a long list without measuring every item", () => {
      const long = Array.from({ length: 400 }, (_, index) => `item ${400 - index}`);
      const view = render(<List follow items={long} />);
      const measure = vi.mocked(HTMLElement.prototype.getBoundingClientRect);
      measure.mockClear();
      readerScrollsTo(10_000);
      const itemsMeasured = measure.mock.contexts.filter(
        (element) => (element as HTMLElement).tagName === "LI",
      ).length;
      expect(itemsMeasured).toBeLessThan(20);
      view.rerender(<List follow items={["item 401", ...long]} />);
      expect(scroller().scrollTop).toBe(10_050);
    });

    it("forgets the place when the list stops following", () => {
      const view = render(<List follow items={newest} />);
      readerScrollsTo(400);
      view.rerender(<List items={[...newest].reverse()} />);
      expect(scroller().scrollTop).toBe(400);
    });
  });
});
