import { fireEvent, render, renderHook } from "@testing-library/react";
import { useLayoutEffect, useRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import { createFakeComposerSurface } from "@/components/composer/engine/testing/fakeComposerSurface";
import { useAutoGrowTextarea } from "./useAutoGrowTextarea";

// A controllable ResizeObserver stand-in. jsdom has none, so the hook's
// re-measure path is dead unless we provide one. We capture the callback so
// the test can fire it to simulate "layout settled".
let roCallback: ResizeObserverCallback | null = null;
class FakeResizeObserver {
  constructor(cb: ResizeObserverCallback) {
    roCallback = cb;
  }
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/**
 * Override the element's ``scrollHeight`` (jsdom reports 0 — no layout).
 * Set ``px`` to simulate a laid-out element of that content height.
 */
function stubScrollHeight(el: HTMLElement, px: number): void {
  Object.defineProperty(el, "scrollHeight", {
    configurable: true,
    get: () => px,
  });
}

function Harness({
  value,
  onGrowth,
  maxRows = 10,
}: {
  value: string;
  onGrowth?: (px: number) => void;
  maxRows?: number;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useAutoGrowTextarea(ref, value, maxRows, onGrowth);
  // Inline line-height/padding so getComputedStyle returns real numbers
  // (jsdom reflects inline styles), letting the maxHeight math run. The
  // wrapper mirrors both composers, where the textarea sits in a box of its
  // own that the hook pins while it collapses to measure.
  return (
    <div data-testid="wrapper">
      <textarea
        ref={ref}
        data-testid="ta"
        defaultValue={value}
        style={{ lineHeight: "20px", paddingTop: "0px", paddingBottom: "0px" }}
      />
    </div>
  );
}

function focusScrolledDraft(ta: HTMLTextAreaElement) {
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
  ta.scrollTop = 120;
}

function prepareScrolledTextarea(ta: HTMLTextAreaElement) {
  stubScrollHeight(ta, 800);
  Object.defineProperty(ta, "clientHeight", { configurable: true, value: 200 });
  focusScrolledDraft(ta);
}

function scrollAfterImeCommit(ta: HTMLTextAreaElement) {
  prepareScrolledTextarea(ta);
  fireEvent.compositionEnd(ta);
  return ta.scrollTop;
}

function renderCappedDraft() {
  const { getByTestId, rerender } = render(<Harness value="long draft" />);
  const ta = getByTestId("ta") as HTMLTextAreaElement;
  stubScrollHeight(ta, 800);
  Object.defineProperty(ta, "clientHeight", { get: () => parseFloat(ta.style.height) });
  roCallback?.([], {} as ResizeObserver);
  focusScrolledDraft(ta);
  return { ta, wrapper: getByTestId("wrapper"), rerender };
}

beforeEach(() => {
  roCallback = null;
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useAutoGrowTextarea", () => {
  it("does not collapse the height when the element is not laid out yet", () => {
    // Reproduces the post-delete route swap: ChatPage stays mounted and
    // swaps in the landing composer, so the fresh textarea mounts before
    // layout settles and scrollHeight reads 0. The hook must NOT lock in a
    // collapsed/NaN height here — that clipped the placeholder (the bug).
    const { getByTestId } = render(<Harness value="" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    // scrollHeight defaults to 0 in jsdom (no layout). The guard leaves the
    // height at "auto" rather than setting "0px"/"NaNpx". A failure here
    // (e.g. "0px") means the guard regressed and the placeholder would clip.
    expect(ta.style.height).toBe("auto");
  });

  it("re-measures once layout settles and the ResizeObserver fires", () => {
    const { getByTestId } = render(<Harness value="" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    // Layout has now settled: the content box is one 20px line tall.
    stubScrollHeight(ta, 20);
    expect(roCallback).not.toBeNull();
    // Fire the observer the way the browser would after the box gains size.
    roCallback?.([], {} as ResizeObserver);
    // 20px content fits under the 10-row cap, so height tracks scrollHeight
    // exactly. A failure (still "auto") means the observer isn't wired up and
    // the box would never recover from the mid-swap 0-height measurement.
    expect(ta.style.height).toBe("20px");
  });

  it("caps the height at maxRows and then lets the textarea scroll", () => {
    const { getByTestId } = render(<Harness value="x" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    // 40 lines of 20px = 800px content, far past the 10-row cap.
    stubScrollHeight(ta, 800);
    roCallback?.([], {} as ResizeObserver);
    // Capped at 10 rows * 20px lineHeight + 0 padding = 200px, so a long
    // prompt scrolls instead of growing without bound. A larger value means
    // the maxRows clamp regressed.
    expect(ta.style.height).toBe("200px");
  });

  it.each(["long draft!", "long draf"])(
    "reveals the end caret after editing a scrolled-up draft to %j",
    (value) => {
      const { ta, rerender } = renderCappedDraft();
      // The browser updates the value and selection before React commits the edit.
      ta.value = value;
      ta.setSelectionRange(value.length, value.length);
      rerender(<Harness value={value} />);

      expect(ta.style.height).toBe("200px");
      expect(ta.scrollTop).toBe(600);
    },
  );

  it("reveals the end caret on compositionend without another value render", () => {
    const { ta } = renderCappedDraft();
    fireEvent.compositionStart(ta);
    fireEvent.compositionEnd(ta);
    expect(ta.scrollTop).toBe(600);
  });

  it("tracks edits and IME across editors without ResizeObserver", ({ onTestFinished }) => {
    vi.stubGlobal("ResizeObserver", undefined);
    const surface = createFakeComposerSurface("draft");
    onTestFinished(() => {
      surface.unregister();
      surface.element.remove();
    });
    const ref: { current: ComposerTextTarget } = { current: surface };
    const { rerender } = renderHook(() => useAutoGrowTextarea(ref, ref.current.value));
    surface.value += "!";
    rerender();

    const { getByRole } = render(
      <textarea defaultValue={surface.value} style={{ lineHeight: "20px", padding: 0 }} />,
    );
    const ta = getByRole("textbox") as HTMLTextAreaElement;
    prepareScrolledTextarea(ta);
    ref.current = ta;
    rerender();
    expect(ta.scrollTop).toBe(120);

    // Backspace restores the draft from before the other editor's last edit.
    ta.value = "draft";
    ta.setSelectionRange(ta.value.length, ta.value.length);
    rerender();
    expect(ta.scrollTop).toBe(600);

    expect(scrollAfterImeCommit(ta)).toBe(600);
    ref.current = surface;
    rerender();
    expect(scrollAfterImeCommit(ta)).toBe(120);
  });

  it.each([
    { scenario: "an earlier caret", focused: true, start: 10, end: 10 },
    { scenario: "a selection through the end", focused: true, start: 10, end: 11 },
    { scenario: "an unfocused textarea", focused: false, start: 11, end: 11 },
  ])(
    "preserves manual scroll on edit and compositionend with $scenario",
    ({ focused, start, end }) => {
      const { ta, rerender } = renderCappedDraft();
      if (!focused) ta.blur();
      ta.value = "long draf!t";
      ta.setSelectionRange(start, end);
      rerender(<Harness value={ta.value} />);
      expect(ta.scrollTop).toBe(120);

      fireEvent.compositionEnd(ta);
      expect(ta.scrollTop).toBe(120);
    },
  );

  it("keeps a manual scroll on passive resize even if pinning overflow resets it", () => {
    const { ta, wrapper, rerender } = renderCappedDraft();
    const growth: number[] = [];
    ta.style.width = "300px";
    ta.value += "!";
    ta.setSelectionRange(ta.value.length, ta.value.length);
    rerender(<Harness value={ta.value} onGrowth={(px) => growth.push(px)} />);
    expect(growth).toEqual([180]);
    ta.scrollTop = 120;

    wrapper.getBoundingClientRect = () => ({ height: 200 }) as DOMRect;
    let offset = ta.scrollTop;
    Object.defineProperty(ta, "scrollTop", {
      get: () => (wrapper.style.height || ta.style.overflowY === "hidden" ? 0 : offset),
      set: (value: number) => {
        offset = value;
      },
    });

    // A new width must trigger a measure even though the height stays capped.
    ta.style.width = "280px";
    roCallback?.([], {} as ResizeObserver);
    expect(growth).toEqual([180, 180]);
    expect(ta.scrollTop).toBe(120);
  });

  it("holds the wrapper's height while the textarea collapses to measure", () => {
    // The collapse to "auto" is a one-row box. Left free to reach the page it
    // briefly shortens the composer, and the browser clamps the transcript's
    // scrollTop against the taller viewport that opens up — a clamp that
    // sticks, shunting the chat down a line on every keystroke. jsdom can't
    // reproduce the clamp (no layout), so assert the invariant that prevents
    // it: the wrapper's box is fixed for as long as the textarea is collapsed.
    const { getByTestId } = render(<Harness value="two\nlines" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    const wrapper = getByTestId("wrapper") as HTMLDivElement;
    wrapper.getBoundingClientRect = () => ({ height: 100 }) as DOMRect;

    // scrollHeight is read while the textarea is collapsed, so it's the one
    // moment that sees the layout the rest of the page would have seen.
    let wrapperHeightWhileCollapsed: string | null = null;
    let wrapperOverflowWhileCollapsed: string | null = null;
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => {
        wrapperHeightWhileCollapsed = wrapper.style.height;
        wrapperOverflowWhileCollapsed = wrapper.style.overflow;
        return 40;
      },
    });
    roCallback?.([], {} as ResizeObserver);

    expect(wrapperHeightWhileCollapsed).toBe("100px");
    expect(wrapperOverflowWhileCollapsed).toBe("hidden");
    // Released again once the real height is on, so the wrapper goes back to
    // tracking its content instead of freezing at the pinned value.
    expect(wrapper.style.height).toBe("");
    expect(wrapper.style.overflow).toBe("");
    expect(ta.style.height).toBe("40px");
  });

  it("measures a replacement textarea and handles IME commits only while it is mounted", () => {
    const growth: number[] = [];
    function Swapping({ generation }: { generation: number }) {
      const ref = useRef<HTMLTextAreaElement>(null);
      useAutoGrowTextarea(ref, "same draft", 10, (px) => growth.push(px));
      return (
        <textarea
          key={generation}
          ref={ref}
          defaultValue="same draft"
          style={{ lineHeight: "20px", paddingTop: "0px", paddingBottom: "0px" }}
        />
      );
    }
    const { container, getByRole, rerender, unmount } = render(<Swapping generation={1} />);
    const first = getByRole("textbox") as HTMLTextAreaElement;
    expect(growth).toHaveLength(1);

    // The draft is unchanged, but the new element still needs its height.
    rerender(<Swapping generation={2} />);

    expect(growth).toHaveLength(2);

    const second = getByRole("textbox") as HTMLTextAreaElement;
    // Reattach retired nodes so focus checks alone can't mask a stale listener.
    container.append(first);
    expect(scrollAfterImeCommit(first)).toBe(120);
    expect(scrollAfterImeCommit(second)).toBe(600);
    unmount();
    container.append(second);
    expect(scrollAfterImeCommit(second)).toBe(120);
  });

  it("re-measures only a box the last measure did not size", () => {
    // Every measure collapses and re-sizes the textarea, three layouts each. The
    // observer's first report after observe() and the report of the measure's own
    // height write show the box it just sized, which would measure the same.
    const growth: number[] = [];
    const { getByTestId } = render(<Harness value="x" onGrowth={(px) => growth.push(px)} />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    // jsdom has no layout, so an inline width stands in for the laid-out one.
    ta.style.width = "300px";
    stubScrollHeight(ta, 40);
    const report = () => roCallback?.([], {} as ResizeObserver);

    // The mount measure found no layout, so the first box is measured.
    report();
    expect(ta.style.height).toBe("40px");
    expect(growth).toEqual([0, 20]);

    // The measure's own height write comes back unchanged: nothing to redo. The
    // content height changes too, so a measure here would have resized the box.
    stubScrollHeight(ta, 52);
    report();
    expect(ta.style.height).toBe("40px");
    expect(growth).toEqual([0, 20]);

    // A narrower box re-wraps the draft, so it is measured again.
    ta.style.width = "280px";
    stubScrollHeight(ta, 60);
    report();
    expect(ta.style.height).toBe("60px");
    expect(growth).toEqual([0, 20, 40]);

    // So does more padding at the same border box: the content box narrowed.
    ta.style.paddingLeft = "8px";
    stubScrollHeight(ta, 80);
    report();
    expect(ta.style.height).toBe("80px");
    expect(growth).toEqual([0, 20, 40, 60]);
  });

  it("skips the box it sized under a scaled ancestor", () => {
    // An opening dialog scales its content in, which shrinks the client rect but not the
    // laid-out box the observer reports. jsdom can't transform, so the rect is stubbed.
    const growth: number[] = [];
    const { getByTestId } = render(<Harness value="x" onGrowth={(px) => growth.push(px)} />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    ta.style.width = "300px";
    ta.getBoundingClientRect = () => ({ width: 285, height: 38 }) as DOMRect;
    stubScrollHeight(ta, 40);
    roCallback?.([], {} as ResizeObserver);
    expect(growth).toEqual([0, 20]);

    // The scale-in moves on before the measure's own height write comes back, so the
    // client rect no longer matches the one at measure time. A measure would resize to 52px.
    ta.getBoundingClientRect = () => ({ width: 294, height: 39.2 }) as DOMRect;
    stubScrollHeight(ta, 52);
    roCallback?.(
      [{ borderBoxSize: [{ inlineSize: 300, blockSize: 40 }] } as unknown as ResizeObserverEntry],
      {} as ResizeObserver,
    );
    expect(ta.style.height).toBe("40px");
    expect(growth).toEqual([0, 20]);
  });

  it("reports no growth while the element has no layout", () => {
    // Mid route swap scrollHeight reads 0 and the height is left alone. The
    // growth has to be published anyway: a caller offsetting its layout by the
    // last value would otherwise hold that offset until the next measure.
    const growth: number[] = [];
    render(<Harness value="two rows" onGrowth={(px) => growth.push(px)} />);
    expect(growth).toEqual([0]);
  });

  it("reports how far past one row the box has grown", () => {
    // Callers use this to react to the textarea's capped growth without
    // remeasuring its content independently.
    const growth: number[] = [];
    const onGrowth = (px: number) => growth.push(px);
    const { getByTestId, rerender } = render(<Harness value="x" onGrowth={onGrowth} />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;

    // One 20px row: resting height, nothing to float.
    stubScrollHeight(ta, 20);
    roCallback?.([], {} as ResizeObserver);
    expect(growth.at(-1)).toBe(0);

    // Four rows: three of them past resting.
    stubScrollHeight(ta, 80);
    rerender(<Harness value={"x\n\n\n"} onGrowth={onGrowth} />);
    expect(growth.at(-1)).toBe(60);

    // That measure's own height write comes back: it is the box the draft change sized,
    // so it is skipped even though a measure would now find more content.
    stubScrollHeight(ta, 100);
    roCallback?.([], {} as ResizeObserver);
    expect(ta.style.height).toBe("80px");
    expect(growth.at(-1)).toBe(60);

    // Past the 10-row cap the box scrolls instead of growing, so the reported
    // growth caps with it rather than tracking the content.
    stubScrollHeight(ta, 800);
    rerender(<Harness value={"y\n".repeat(40)} onGrowth={onGrowth} />);
    expect(growth.at(-1)).toBe(180);
  });

  it("pins the textarea's overflow while collapsed and restores it after", () => {
    // Gecko paints the collapsed one-row box's overflow of its draft as a
    // caret jump for the layout the measure lasts. Assert the invariant that
    // prevents it: the textarea clips its own overflow for exactly as long
    // as it is collapsed. Blink suppresses the intermediate paint, which is
    // why only Firefox-based browsers show the bounce.
    const { getByTestId } = render(<Harness value="two\nlines" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    const wrapper = getByTestId("wrapper") as HTMLDivElement;
    wrapper.getBoundingClientRect = () => ({ height: 100 }) as DOMRect;

    let overflowWhileCollapsed: string | null = null;
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => {
        overflowWhileCollapsed = ta.style.overflowY;
        return 40;
      },
    });
    roCallback?.([], {} as ResizeObserver);

    expect(overflowWhileCollapsed).toBe("hidden");
    // Released once the real height is on, so a capped draft still scrolls
    // (the CSS class governs overflow between measures).
    expect(ta.style.overflowY).toBe("");
    expect(ta.style.height).toBe("40px");
  });

  it("restores the scroll offset after collapse and clamps it as the draft shrinks", () => {
    const { ta, wrapper, rerender } = renderCappedDraft();
    // The observer skips a box it already sized, so start the resize at 100px.
    wrapper.getBoundingClientRect = () => ({ height: 100 }) as DOMRect;
    ta.style.height = "100px";
    ta.scrollTop = 300;

    // Simulate Gecko dropping the offset when the textarea collapses to measure.
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => {
        if (ta.style.height === "auto") ta.scrollTop = 0;
        return 800;
      },
    });
    roCallback?.([], {} as ResizeObserver);
    expect(ta.style.height).toBe("200px");
    expect(ta.scrollTop).toBe(300);

    // Only stub the height on edits so the hook has to clear the offset itself.
    ta.value = "shorter";
    ta.setSelectionRange(2, 2);
    stubScrollHeight(ta, 240);
    rerender(<Harness value={ta.value} />);
    expect(ta.scrollTop).toBe(40);

    ta.value = "short";
    ta.setSelectionRange(5, 5);
    stubScrollHeight(ta, 40);
    rerender(<Harness value={ta.value} />);
    expect(ta.style.height).toBe("40px");
    expect(ta.scrollTop).toBe(0);
  });

  it("reads the offsets before pinning and the sized box after releasing", () => {
    // A read that follows a style write forces a layout of its own. Offsets read
    // before the pin share the layout the wrapper's rect already took, and the
    // release lands before the readback, so the caller's next read is free.
    const { getByTestId } = render(<Harness value="two\nlines" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    const wrapper = getByTestId("wrapper") as HTMLDivElement;
    wrapper.getBoundingClientRect = () => ({ height: 100 }) as DOMRect;
    stubScrollHeight(ta, 40);
    const reads: { property: string; pinned: boolean }[] = [];
    let scrollTop = 30;
    const record = (property: string) =>
      reads.push({ property, pinned: wrapper.style.height !== "" });
    Object.defineProperty(ta, "scrollTop", {
      configurable: true,
      get: () => {
        record("scrollTop");
        return scrollTop;
      },
      set: (value: number) => {
        scrollTop = value;
      },
    });
    Object.defineProperty(ta, "clientHeight", {
      configurable: true,
      get: () => {
        record("clientHeight");
        return 20;
      },
    });
    roCallback?.([], {} as ResizeObserver);

    expect(reads).toEqual([
      { property: "scrollTop", pinned: false },
      { property: "clientHeight", pinned: false },
    ]);
    // The offset still comes back, bounded by the sized box.
    expect(scrollTop).toBe(20);
  });

  it("reports growth only after the measurement guards are released", () => {
    // A caller reacts to growth by re-pinning a sibling viewport (the
    // transcript under a growing composer) in the same task as the height
    // change. That pin must read the released geometry: while the wrapper is
    // still pinned at its old height the sibling hasn't shrunk yet, so a pin
    // written then is a silent no-op and the next paint bounces anyway.
    let observed: { ta: HTMLTextAreaElement; wrapper: HTMLDivElement } | null = null;
    const guardStates: { px: number; released: boolean }[] = [];
    const probe = (px: number) => {
      // The mount-time measure reports 0 before `observed` is set; only the
      // post-observer reports (the ones this test is about) are recorded.
      if (!observed) return;
      const { ta, wrapper } = observed;
      guardStates.push({
        px,
        released:
          wrapper.style.height === "" && wrapper.style.overflow === "" && ta.style.overflowY === "",
      });
    };
    const { getByTestId } = render(<Harness value="two\nlines" onGrowth={probe} />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    const wrapper = getByTestId("wrapper") as HTMLDivElement;
    observed = { ta, wrapper };

    wrapper.getBoundingClientRect = () => ({ height: 100 }) as DOMRect;
    stubScrollHeight(ta, 40);
    roCallback?.([], {} as ResizeObserver);

    // The reported growth: 40px box minus the 20px resting row.
    expect(guardStates.at(-1)?.px).toBe(20);
    expect(guardStates.at(-1)?.released).toBe(true);
  });

  it("restores ancestor scrollTop if style.height = auto triggers parent scroll offset drop", () => {
    let parentScrollTop = 150;
    function ScrollParentHarness({ value }: { value: string }) {
      const parentRef = useRef<HTMLDivElement>(null);
      const ref = useRef<HTMLTextAreaElement>(null);
      useAutoGrowTextarea(ref, value, 10);

      useLayoutEffect(() => {
        if (parentRef.current) {
          Object.defineProperty(parentRef.current, "scrollTop", {
            configurable: true,
            get: () => parentScrollTop,
            set: (v: number) => {
              parentScrollTop = v;
            },
          });
        }
      }, []);

      return (
        <div
          ref={parentRef}
          data-testid="scroll-parent"
          style={{ overflow: "auto", height: "200px" }}
        >
          <div data-testid="wrapper">
            <textarea
              ref={ref}
              data-testid="ta"
              value={value}
              onChange={() => {}}
              style={{ lineHeight: "20px", paddingTop: "0px", paddingBottom: "0px" }}
            />
          </div>
        </div>
      );
    }

    const { getByTestId } = render(<ScrollParentHarness value="hello" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;

    stubScrollHeight(ta, 40);

    // When ta collapses, Gecko might adjust parent.scrollTop
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => {
        if (ta.style.height === "auto") {
          parentScrollTop = 0;
        }
        return 40;
      },
    });

    roCallback?.([], {} as ResizeObserver);
    expect(ta.style.height).toBe("40px");
    expect(parentScrollTop).toBe(150);
  });

  it("keeps a scrolled-up draft in place when only maxRows changes", () => {
    const { ta, rerender } = renderCappedDraft();
    let collapses = 0;
    // Simulate Gecko dropping the offset if the textarea collapses to measure.
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => {
        if (ta.style.height === "auto") {
          collapses++;
          ta.scrollTop = 0;
        }
        return 800;
      },
    });

    // A quote added above the composer lowers maxRows; removing it raises it back.
    rerender(<Harness value="long draft" maxRows={8} />);
    expect(ta.style.height).toBe("160px");
    expect(ta.scrollTop).toBe(120);
    rerender(<Harness value="long draft" maxRows={10} />);
    expect(ta.style.height).toBe("200px");
    expect(ta.scrollTop).toBe(120);
    expect(collapses).toBe(0);
  });

  it("skips style.height = auto collapse when text is appending", () => {
    let collapsedToAutoCount = 0;
    function DynamicHarness({ value }: { value: string }) {
      const ref = useRef<HTMLTextAreaElement>(null);
      useAutoGrowTextarea(ref, value, 10);
      return (
        <div data-testid="wrapper">
          <textarea
            ref={ref}
            data-testid="ta"
            value={value}
            onChange={() => {}}
            style={{ lineHeight: "20px", paddingTop: "0px", paddingBottom: "0px" }}
          />
        </div>
      );
    }

    const { getByTestId, rerender } = render(<DynamicHarness value="line 1" />);
    const ta = getByTestId("ta") as HTMLTextAreaElement;
    stubScrollHeight(ta, 20);

    let observedHeight = "";
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => {
        if (ta.style.height === "auto") {
          collapsedToAutoCount++;
        }
        return observedHeight === "40px" ? 40 : 20;
      },
    });

    roCallback?.([], {} as ResizeObserver);
    const initialCollapses = collapsedToAutoCount;

    // Now append text: "line 1" -> "line 1\nline 2"
    observedHeight = "40px";
    rerender(<DynamicHarness value="line 1\nline 2" />);

    // Appending must NOT have collapsed ta.style.height to "auto"
    expect(collapsedToAutoCount).toBe(initialCollapses);
    expect(ta.style.height).toBe("40px");
  });
});
