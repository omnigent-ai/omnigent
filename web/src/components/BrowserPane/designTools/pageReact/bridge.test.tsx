import { render } from "@testing-library/react";
import { memo } from "react";
import type * as React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import "./bridge";

// A page's React app, rendered for real; the bridge reads React's own fiber data.
function Title({ text }: { text: string }) {
  return <h1 data-testid="title">{text}</h1>;
}

function OrderItem({ name }: { name: string }) {
  return (
    <li>
      <span>{name}</span>
    </li>
  );
}

function OrderSummary() {
  return (
    <section data-testid="summary">
      <Title text="Your order" />
      <ul>
        {["Burrito bowl", "Chips"].map((name) => (
          <OrderItem key={name} name={name} />
        ))}
      </ul>
      <button type="button">Place order</button>
    </section>
  );
}

function App() {
  return (
    <main>
      <OrderSummary />
    </main>
  );
}

let container: HTMLElement;
const bridge = () => window.omnigentReact!;
const byTestId = (id: string) => container.querySelector(`[data-testid="${id}"]`)!;

beforeEach(() => {
  ({ container } = render(<App />));
});

describe("the page's React bridge", () => {
  it("names the components around an element, the nearest first", async () => {
    const button = container.querySelector("button")!;
    const details = await bridge().describe(button);
    expect(details?.components.slice(0, 2)).toEqual(["OrderSummary", "App"]);
  });

  it("gives a list item's key, so the agent can tell mapped items apart", async () => {
    const chips = [...container.querySelectorAll("span")].find(
      (span) => span.textContent === "Chips",
    )!;
    const details = await bridge().describe(chips);
    expect(details?.components[0]).toBe("OrderItem");
    expect(details?.key).toBe("Chips");
  });

  it("steps out to the component around an element, then further, and says when it can", async () => {
    const span = container.querySelector("span")!;
    const item = bridge().enclosingComponentElement(span);
    expect(item?.tagName).toBe("LI");
    const summary = bridge().enclosingComponentElement(item!);
    expect(summary).toBe(byTestId("summary"));
    expect((await bridge().describe(span))?.enclosing).toBe(true);
    const main = bridge().enclosingComponentElement(summary!);
    expect(main?.tagName).toBe("MAIN");
    // Nothing further out renders more than App's <main>.
    expect(bridge().enclosingComponentElement(main!)).toBeNull();
    expect((await bridge().describe(main!))?.enclosing).toBeUndefined();
  });

  it("says where the element's JSX is written, and where its component is used", async () => {
    const details = await bridge().describe(container.querySelector("button")!);
    // React 18's dev JSX records it: `<button>` in OrderSummary, `<OrderSummary />` in App.
    expect(details?.source).toMatchObject({ file: expect.stringMatching(/bridge\.test\.tsx$/) });
    expect(details?.source?.line).toBeLessThan(details!.componentSource!.line!);
  });

  it("names components without reading sources for a brief lookup", async () => {
    const details = await bridge().describe(byTestId("title"), { brief: true });
    expect(details).toEqual({ components: ["Title", "OrderSummary", "App"], enclosing: true });
  });

  it("knows nothing about an element React didn't render", async () => {
    const plain = document.createElement("p");
    document.body.append(plain);
    expect(await bridge().describe(plain)).toBeNull();
    expect(bridge().enclosingComponentElement(plain)).toBeNull();
    plain.remove();
  });
});

describe("what the page says about an element itself", () => {
  const offer = (fn: unknown) =>
    Object.defineProperty(window, "omnigentPageDetails", {
      value: fn,
      configurable: true,
      writable: true,
    });
  afterEach(() => {
    Reflect.deleteProperty(window, "omnigentPageDetails");
    vi.useRealTimers();
  });

  it("adds the page's own details, given the element", async () => {
    const seen: unknown[] = [];
    offer((el: Element, options: unknown) => {
      seen.push(el.tagName, options);
      return {
        lines: [{ label: "Template component", value: "card_1 (product-list)" }],
      };
    });
    const details = await bridge().describe(byTestId("title"));
    expect(details?.page).toEqual({
      lines: [{ label: "Template component", value: "card_1 (product-list)" }],
    });
    expect(seen).toEqual(["H1", {}]);
  });

  it("waits for a promise, but not for a slow page", async () => {
    offer(async () => ({ lines: [{ label: "A", value: "b" }] }));
    expect((await bridge().describe(byTestId("title")))?.page).toEqual({
      lines: [{ label: "A", value: "b" }],
    });
    vi.useFakeTimers();
    offer(() => new Promise(() => {}));
    const pending = bridge().describe(byTestId("title"));
    await vi.advanceTimersByTimeAsync(1000);
    const details = await pending;
    expect(details?.components[0]).toBe("Title");
    expect(details && "page" in details).toBe(false);
  });

  it("goes on without the page's details when it throws, or offers no function", async () => {
    offer(() => {
      throw new Error("page bug");
    });
    expect(await bridge().describe(byTestId("title"))).not.toHaveProperty("page");
    offer({ lines: [] });
    expect(await bridge().describe(byTestId("title"))).not.toHaveProperty("page");
  });

  it("goes on without a hook that answers late, even synchronously", async () => {
    // A synchronous hook keeps the timer from firing, so lateness shows only on the clock.
    let now = 0;
    const clock = vi.spyOn(performance, "now").mockImplementation(() => now);
    try {
      offer(() => {
        now += 1100;
        return { lines: [{ label: "A", value: "b" }] };
      });
      expect(await bridge().describe(byTestId("title"))).not.toHaveProperty("page");
    } finally {
      clock.mockRestore();
    }
  });

  it("copies only the reply's lines, bounded", async () => {
    offer(() => ({
      lines: [
        ...Array.from({ length: 20 }, (_, i) => ({ label: `L${i}`, value: "v", extra: "x" })),
      ],
      unused: "u".repeat(1_000_000),
    }));
    const page = (await bridge().describe(byTestId("title")))?.page as {
      lines: unknown[];
    };
    expect(page).not.toHaveProperty("unused");
    expect(page.lines).toHaveLength(16);
    expect(page.lines[0]).toEqual({ label: "L0", value: "v" });
  });

  it("copies by index, whatever the reply's own methods do, and never splits a pair", async () => {
    const lines = [{ label: "A", value: `${"x".repeat(999)}\u{10400}` }];
    Object.defineProperty(lines, "slice", { value: () => ({ map: () => 1n }) });
    offer(() => ({ lines }));
    const page = (await bridge().describe(byTestId("title")))?.page as {
      lines: { value: string }[];
    };
    expect(page.lines).toHaveLength(1);
    expect(page.lines[0]!.value).toBe("x".repeat(999));
  });

  it("doesn't ask the page while hovering (a brief lookup)", async () => {
    const asked = vi.fn(() => ({ lines: [{ label: "A", value: "b" }] }));
    offer(asked);
    const details = await bridge().describe(byTestId("title"), { brief: true });
    expect(details).not.toHaveProperty("page");
    expect(asked).not.toHaveBeenCalled();
  });

  it("ignores an element with that id, which isn't the page's offer", async () => {
    const decoy = document.createElement("div");
    decoy.id = "omnigentPageDetails";
    document.body.append(decoy);
    try {
      expect(await bridge().describe(byTestId("title"))).not.toHaveProperty("page");
    } finally {
      decoy.remove();
    }
  });

  it("passes back plain strings only", async () => {
    offer(() => ({
      lines: [
        { label: "A", value: "b", el: document.body, fn: () => 1 },
        { label: document.body, value: 3 },
      ],
    }));
    const page = (await bridge().describe(byTestId("title")))?.page as { lines: object[] };
    expect(page.lines[0]).toStrictEqual({ label: "A", value: "b" });
    expect(page.lines[1]).toStrictEqual({ label: undefined, value: undefined });
  });
});

describe("the bridge on trickier trees", () => {
  const describeEl = (el: Element) => window.omnigentReact!.describe(el);
  const stepOut = (el: Element) => window.omnigentReact!.enclosingComponentElement(el);

  it("gives markup React didn't render its container's source, not a source of its own", async () => {
    function Html() {
      return <div data-testid="html" dangerouslySetInnerHTML={{ __html: "<b>raw</b>" }} />;
    }
    const { container: tree } = render(<Html />);
    const details = await describeEl(tree.querySelector("b")!);
    expect(details?.source).toBeUndefined();
    expect(details?.containerSource?.file).toMatch(/bridge\.test\.tsx$/);
    expect(details?.outsideReact).toBe(true);
  });

  it("names one-letter components", async () => {
    function X() {
      return <i>x</i>;
    }
    const { container: tree } = render(<X />);
    expect((await describeEl(tree.querySelector("i")!))?.components[0]).toBe("X");
  });

  it("keeps each instance of a recursive component, and steps out through them", () => {
    function TreeNode({ depth }: { depth: number }) {
      return (
        <li data-depth={depth}>
          {depth > 0 && (
            <ul>
              <TreeNode depth={depth - 1} />
            </ul>
          )}
        </li>
      );
    }
    const { container: tree } = render(
      <ul>
        <TreeNode depth={1} />
      </ul>,
    );
    const inner = tree.querySelector('[data-depth="0"]')!;
    expect(stepOut(inner)).toBe(tree.querySelector('[data-depth="1"]'));
  });

  it("finds a list item's key in a one-item list, and below nested wrappers", async () => {
    function Text({ value }: { value: string }) {
      return <span>{value}</span>;
    }
    function ItemTitle({ value }: { value: string }) {
      return <Text value={value} />;
    }
    function Item({ value }: { value: string }) {
      return (
        <li>
          <ItemTitle value={value} />
        </li>
      );
    }
    const { container: tree } = render(
      <ul>
        {["only"].map((value) => (
          <Item key={`order-${value}`} value={value} />
        ))}
      </ul>,
    );
    expect((await describeEl(tree.querySelector("span")!))?.key).toBe("order-only");
  });

  it("steps out to the later root of a fragment component that holds the pick", () => {
    function Panel() {
      return (
        <>
          <h2>ItemTitle</h2>
          <section data-testid="body">
            <button type="button">Go</button>
          </section>
        </>
      );
    }
    function Page() {
      return (
        <main>
          <Panel />
        </main>
      );
    }
    const { container: tree } = render(<Page />);
    expect(stepOut(tree.querySelector("button")!)).toBe(tree.querySelector('[data-testid="body"]'));
  });

  it("says nothing on a production build, which has no dev data", async () => {
    const el = document.createElement("p");
    Object.assign(el, { __reactFiber$prod: { tag: 5, return: null, child: null } });
    document.body.append(el);
    expect(await describeEl(el)).toBeNull();
    el.remove();
  });

  it("names components in scripts without upper and lower case", async () => {
    function 面板() {
      return <em>x</em>;
    }
    const { container: tree } = render(<面板 />);
    expect((await describeEl(tree.querySelector("em")!))?.components[0]).toBe("面板");
  });

  it("keeps a component that renders itself directly, and folds only memo's wrapper", async () => {
    function Nest({ depth }: { depth: number }): React.ReactElement {
      return depth > 0 ? <Nest depth={depth - 1} /> : <s>leaf</s>;
    }
    const Memo = memo(function Card() {
      return <u>card</u>;
    });
    const { container: tree } = render(
      <>
        <Nest depth={2} />
        <Memo />
      </>,
    );
    const nest = await describeEl(tree.querySelector("s")!);
    expect(nest?.components.filter((name) => name === "Nest")).toHaveLength(3);
    const card = await describeEl(tree.querySelector("u")!);
    expect(card?.components.filter((name) => name === "Card")).toHaveLength(1);
  });

  it("steps out past more wrapper components than the prompt names", () => {
    const wrappers = Array.from({ length: 10 }, (_, index) => {
      // Renders its children and nothing of its own.
      const Wrapper = ({ children }: { children: React.ReactNode }) => children;
      Object.defineProperty(Wrapper, "name", { value: `Wrapper${index}` });
      return Wrapper;
    });
    function Outer({ children }: { children: React.ReactNode }) {
      return <section data-testid="outer">{children}</section>;
    }
    const inner = wrappers.reduce<React.ReactNode>(
      (child, Wrapper) => <Wrapper>{child}</Wrapper>,
      <button type="button">Go</button>,
    );
    const { container: tree } = render(<Outer>{inner}</Outer>);
    expect(stepOut(tree.querySelector("button")!)).toBe(
      tree.querySelector('[data-testid="outer"]'),
    );
  });
});
