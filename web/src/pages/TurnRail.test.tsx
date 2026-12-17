// Render + interaction invariants for the TurnRail minimap. The rail's
// scroll-positioning uses IntersectionObserver geometry so its correction and
// interaction retry can be covered here without relying on jsdom layout.
// These tests also cover the layout-independent contract:
// - < 2 turns → renders nothing (nothing to navigate).
// - one tick (button) per turn, in order, with a jump aria-label.
// - clicking a tick scrolls the transcript to that user message.
// - the whole tick band is the hit target (h-2.5, not just the 2px dash), so a
//   click matches the hover zone.
// - the active tick reflects the `activeTurnId` prop (the transcript computes
//   it from the virtualizer's model; the rail no longer scans DOM anchors).

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TurnRail, type Turn } from "./TurnRail";
import { useChatStore } from "@/store/chatStore";

vi.unmock("@tanstack/react-virtual");

// The rail calls scrollToUserMessage on click; stub it so we assert the call
// without needing a real scroll container / DOM anchors.
const scrollSpy = vi.fn();
vi.mock("@/hooks/useUserMessageNav", () => ({
  scrollToUserMessage: (...args: unknown[]) => scrollSpy(...args),
}));

interface ObserverHarness {
  callback: IntersectionObserverCallback;
  observer: IntersectionObserver;
  observe: ReturnType<typeof vi.fn>;
  disconnect: ReturnType<typeof vi.fn>;
}

const observers: ObserverHarness[] = [];

beforeEach(() => {
  observers.length = 0;
  class MockIntersectionObserver implements IntersectionObserver {
    readonly root: Document | Element | null;
    readonly rootMargin: string;
    readonly scrollMargin = "";
    readonly thresholds: readonly number[];
    readonly observe = vi.fn();
    readonly unobserve = vi.fn();
    readonly disconnect = vi.fn();
    readonly takeRecords = () => [];

    constructor(callback: IntersectionObserverCallback, options: IntersectionObserverInit = {}) {
      this.root = options.root ?? null;
      this.rootMargin = options.rootMargin ?? "";
      this.thresholds = Array.isArray(options.threshold)
        ? options.threshold
        : [options.threshold ?? 0];
      observers.push({
        callback,
        observer: this,
        observe: this.observe,
        disconnect: this.disconnect,
      });
    }
  }
  vi.stubGlobal("IntersectionObserver", MockIntersectionObserver);
  mockRailGeometry();
});

function makeTurns(n: number): Turn[] {
  return Array.from({ length: n }, (_, i) => ({
    itemId: `turn_${i}`,
    userText: `prompt number ${i}`,
    responsePreview: `reply preview ${i}`,
  }));
}

function renderRail(turns: Turn[], activeTurnId: string | null = null) {
  return render(
    <TurnRail
      turns={turns}
      hasMoreHistory={false}
      loadingMoreHistory={false}
      activeTurnId={activeTurnId}
    />,
  );
}

function mockRailGeometry() {
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return this.classList.contains("turn-rail-fade") ? 288 : 8;
  });
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(20);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(288);
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return Number.parseFloat((this.firstElementChild as HTMLElement | null)?.style.height ?? "0");
  });
  Object.defineProperty(HTMLElement.prototype, "scrollTo", {
    configurable: true,
    value(this: HTMLElement, options: ScrollToOptions) {
      if (options.top !== undefined) {
        this.scrollTop = options.top;
        this.dispatchEvent(new Event("scroll"));
      }
    },
  });
}

function activeTicks() {
  return screen
    .getAllByRole("button")
    .filter((tick) => tick.firstElementChild?.classList.contains("bg-foreground"));
}

function emitIntersection(
  harness: ObserverHarness,
  target: Element,
  bounds: { rootTop: number; rootBottom: number; targetTop: number; targetBottom: number },
) {
  act(() => {
    harness.callback(
      [
        {
          target,
          time: 0,
          isIntersecting: true,
          intersectionRatio: 1,
          boundingClientRect: {
            top: bounds.targetTop,
            bottom: bounds.targetBottom,
          } as DOMRectReadOnly,
          intersectionRect: {} as DOMRectReadOnly,
          rootBounds: {
            top: bounds.rootTop,
            bottom: bounds.rootBottom,
          } as DOMRectReadOnly,
        },
      ],
      harness.observer,
    );
  });
}

afterEach(() => {
  cleanup();
  scrollSpy.mockReset();
  vi.restoreAllMocks();
  vi.useRealTimers();
  Reflect.deleteProperty(HTMLElement.prototype, "scrollTo");
  Reflect.deleteProperty(document, "elementFromPoint");
  vi.unstubAllGlobals();
});

describe("TurnRail", () => {
  it("skips rendering unchanged props but responds to active ticks and history flags", () => {
    const turns = makeTurns(3);
    // Mapping the ticks counts render work even when React reuses their DOM nodes.
    const renderWork = vi.spyOn(turns, "map");
    const props = {
      turns,
      hasMoreHistory: false,
      loadingMoreHistory: false,
      ensureItemVisible: vi.fn(() => true),
      activeTurnId: "turn_0",
    };
    const view = render(<TurnRail {...props} />);
    renderWork.mockClear();

    view.rerender(<TurnRail {...props} />);
    expect(renderWork).not.toHaveBeenCalled();

    view.rerender(<TurnRail {...props} activeTurnId="turn_1" />);
    expect(renderWork).toHaveBeenCalled();
    expect(activeTicks()).toEqual([screen.getByLabelText("Jump to: prompt number 1")]);
    renderWork.mockClear();

    const loadOlder = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    view.rerender(<TurnRail {...props} activeTurnId="turn_1" hasMoreHistory />);
    expect(renderWork).toHaveBeenCalled();
    const rail = view.container.querySelector<HTMLElement>(".turn-rail-fade")!;
    fireEvent.wheel(rail, { deltaY: -120 });
    expect(loadOlder).toHaveBeenCalledTimes(1);
    loadOlder.mockClear();
    renderWork.mockClear();

    view.rerender(<TurnRail {...props} activeTurnId="turn_1" hasMoreHistory loadingMoreHistory />);
    expect(renderWork).toHaveBeenCalled();
    fireEvent.wheel(rail, { deltaY: -120 });
    expect(loadOlder).not.toHaveBeenCalled();
  });

  it("updates a focused preview and the tick set when turn records change", () => {
    const turns = makeTurns(3);
    const view = renderRail(turns);
    fireEvent.focus(screen.getByLabelText("Jump to: prompt number 0"));
    const changed = [
      { ...turns[0]!, userText: "edited prompt", responsePreview: "streamed reply" },
      ...turns.slice(1),
      { itemId: "new", userText: "new prompt", responsePreview: "" },
    ];
    const renderWork = vi.spyOn(changed, "map");

    view.rerender(
      <TurnRail
        turns={changed}
        hasMoreHistory={false}
        loadingMoreHistory={false}
        activeTurnId={null}
      />,
    );

    expect(renderWork).toHaveBeenCalled();
    expect(screen.getByText("streamed reply")).toBeInTheDocument();
    expect(screen.getByLabelText("Jump to: edited prompt")).toBeInTheDocument();
    expect(screen.getAllByRole("button")).toHaveLength(4);
  });

  it("does not fetch history while automatically aligning the active tick", () => {
    const loadOlder = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container } = render(
      <TurnRail
        turns={makeTurns(60)}
        hasMoreHistory
        loadingMoreHistory={false}
        activeTurnId="turn_59"
      />,
    );
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    rail.scrollBy = vi.fn(() => {
      // A smooth alignment passes through the near-top zone before reaching its
      // target, then an upward re-alignment crosses back through it.
      rail.scrollTop = 20;
      fireEvent.scroll(rail);
      rail.scrollTop = 120;
      fireEvent.scroll(rail);
      rail.scrollTop = 20;
      fireEvent.scroll(rail);
    });
    emitIntersection(observers[0]!, screen.getByLabelText("Jump to: prompt number 59"), {
      rootTop: 0,
      rootBottom: 288,
      targetTop: 590,
      targetBottom: 600,
    });
    expect(rail.scrollBy).toHaveBeenCalled();
    expect(loadOlder).not.toHaveBeenCalled();
  });

  it.each(["pointer", "keyboard", "none"] as const)(
    "fetches on upward rail movement only with reader interaction: %s",
    (interaction) => {
      const loadOlder = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
      const { container } = render(
        <TurnRail turns={makeTurns(60)} hasMoreHistory loadingMoreHistory={false} />,
      );
      const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
      rail.scrollTop = 120;
      fireEvent.scroll(rail);
      if (interaction === "pointer") fireEvent.mouseEnter(rail);
      if (interaction === "keyboard") act(() => screen.getAllByRole("button")[0]!.focus());

      rail.scrollTop = 20;
      fireEvent.scroll(rail);
      expect(loadOlder).toHaveBeenCalledTimes(interaction === "none" ? 0 : 1);

      loadOlder.mockClear();
      rail.scrollTop = 30;
      fireEvent.scroll(rail);
      expect(loadOlder).not.toHaveBeenCalled();
    },
  );

  it.each([
    { hasMoreHistory: true, loadingMoreHistory: false, expected: 1 },
    { hasMoreHistory: false, loadingMoreHistory: false, expected: 0 },
    { hasMoreHistory: true, loadingMoreHistory: true, expected: 0 },
  ])("handles upward wheels without scroll range: %o", ({ expected, ...props }) => {
    const loadOlder = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container } = render(<TurnRail turns={makeTurns(3)} {...props} />);
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    fireEvent.wheel(rail, { deltaY: 120 });
    expect(loadOlder).not.toHaveBeenCalled();
    fireEvent.wheel(rail, { deltaY: -120 });
    expect(loadOlder).toHaveBeenCalledTimes(expected);
  });

  it("renders nothing for a single-turn (or empty) conversation", () => {
    const { container } = renderRail(makeTurns(1));
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing (and does not throw) for an empty conversation", () => {
    // The `turns.length < 2` guard sits after the hooks, so the component still
    // mounts its effects on an empty list; it must render nothing and not throw.
    const { container } = renderRail([]);
    expect(container).toBeEmptyDOMElement();
  });

  it("windows a long rail while preserving its full scroll height and far-turn interactions", () => {
    const { container } = renderRail(makeTurns(1000), "turn_999");
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    expect(screen.getAllByRole("button").length).toBeLessThan(60);
    expect(rail.firstElementChild).toHaveStyle({ height: "8048px" });
    const active = screen.getByLabelText("Jump to: prompt number 999");
    const scrollBy = vi.fn();
    rail.scrollBy = scrollBy;
    emitIntersection(observers[0]!, active, {
      rootTop: 0,
      rootBottom: 288,
      targetTop: 8000,
      targetBottom: 8008,
    });
    expect(scrollBy).toHaveBeenCalledWith({ top: 7752, behavior: "smooth" });

    fireEvent.mouseEnter(rail);
    fireEvent.scroll(rail, { target: { scrollTop: 4000 } });
    const farTick = screen.getByLabelText("Jump to: prompt number 500");
    fireEvent.mouseEnter(farTick, { clientX: 10, clientY: 40 });
    expect(screen.getByText("reply preview 500")).toBeInTheDocument();
    fireEvent.click(farTick);
    expect(scrollSpy.mock.calls.at(-1)?.[0]).toBe("turn_500");
    expect(screen.getAllByRole("button").length).toBeLessThan(60);
  });

  it("adjusts the scroll height without reobserving ticks on scroll", () => {
    let reportTickSize: ((height: number) => void) | undefined;
    const observeTick = vi.fn();
    class MockResizeObserver {
      callback: ResizeObserverCallback;
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback;
      }
      observe(target: Element) {
        if (target.getAttribute("aria-hidden") === "true") {
          observeTick(target);
          reportTickSize = (height) =>
            this.callback(
              [{ borderBoxSize: [{ blockSize: height }] } as unknown as ResizeObserverEntry],
              this as unknown as ResizeObserver,
            );
        }
      }
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal("ResizeObserver", MockResizeObserver);
    const { container } = renderRail(makeTurns(1000));
    const sizer = container.querySelector(".turn-rail-fade")!.firstElementChild;
    expect(sizer).toHaveStyle({ height: "8048px" });
    act(() => reportTickSize!(10));
    expect(sizer).toHaveStyle({ height: "10060px" });
    fireEvent.scroll(sizer!.parentElement!, { target: { scrollTop: 4000 } });
    expect(observeTick).toHaveBeenCalledTimes(1);
    expect(screen.getAllByRole("button").length).toBeLessThan(60);
  });

  it("tabs across a window boundary in either direction and keeps focus mounted while scrolling", () => {
    const { container } = renderRail(makeTurns(1000));
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    fireEvent.scroll(rail, { target: { scrollTop: 4000 } });
    const tick = screen.getByLabelText("Jump to: prompt number 500");
    act(() => tick.focus());
    fireEvent.keyDown(tick, { key: "Tab" });
    expect(screen.getByLabelText("Jump to: prompt number 501")).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "Tab", shiftKey: true });
    expect(tick).toHaveFocus();
    fireEvent.scroll(rail, { target: { scrollTop: 6500 } });
    expect(tick).toHaveFocus();
    expect(screen.queryByLabelText("Jump to: prompt number 499")).not.toBeInTheDocument();
    fireEvent.keyDown(tick, { key: "Tab", shiftKey: true });
    expect(screen.getByLabelText("Jump to: prompt number 499")).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(tick).toHaveFocus();
    expect(screen.getAllByRole("button").length).toBeLessThan(60);
  });

  it("retains the active turn when older history is prepended", () => {
    const original = makeTurns(1000);
    const loadMore = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container, rerender } = renderRail(original, "turn_500");
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    fireEvent.mouseEnter(rail);
    fireEvent.scroll(rail, { target: { scrollTop: 20 } });
    const active = screen.getByLabelText("Jump to: prompt number 500");
    const earlier = makeTurns(200).map((turn) => ({ ...turn, itemId: `old_${turn.itemId}` }));
    rerender(
      <TurnRail
        turns={[...earlier, ...original]}
        activeTurnId="turn_500"
        hasMoreHistory
        loadingMoreHistory={false}
      />,
    );
    expect(screen.getByLabelText("Jump to: prompt number 500")).toBe(active);
    expect(activeTicks()).toEqual([active]);
    expect(rail.scrollTop).toBe(1620);
    fireEvent.wheel(rail, { deltaY: -100 });
    expect(loadMore).not.toHaveBeenCalled();
    rerender(
      <TurnRail
        turns={[...earlier, ...original, { itemId: "new", userText: "new", responsePreview: "" }]}
        activeTurnId="turn_500"
        hasMoreHistory
        loadingMoreHistory={false}
      />,
    );
    expect(rail.scrollTop).toBe(1620);
    expect(screen.getAllByRole("button").length).toBeLessThan(60);
  });

  it("attaches history handling when a second turn makes the rail visible", () => {
    const loadMore = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container, rerender } = render(
      <TurnRail turns={makeTurns(1)} hasMoreHistory loadingMoreHistory={false} />,
    );
    rerender(<TurnRail turns={makeTurns(2)} hasMoreHistory loadingMoreHistory={false} />);
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    fireEvent.wheel(rail, { deltaY: -100 });
    expect(loadMore).toHaveBeenCalledOnce();
  });

  it("renders one tick per turn once there are at least two", () => {
    renderRail(makeTurns(4));
    const ticks = screen.getAllByRole("button");
    expect(ticks).toHaveLength(4);
  });

  it("labels each tick with its user text for jump-to affordance", () => {
    renderRail(makeTurns(3));
    expect(screen.getByLabelText("Jump to: prompt number 0")).toBeInTheDocument();
    expect(screen.getByLabelText("Jump to: prompt number 2")).toBeInTheDocument();
  });

  it("scrolls the transcript to the clicked turn's message", () => {
    renderRail(makeTurns(3));
    fireEvent.click(screen.getByLabelText("Jump to: prompt number 1"));
    expect(scrollSpy).toHaveBeenCalledTimes(1);
    expect(scrollSpy.mock.calls[0]![0]).toBe("turn_1");
  });

  it("gives each tick a wide, full-height pointer hit band", () => {
    // The clickable button is h-2 (full pitch) so clicking anywhere in a
    // tick's band navigates — matching the hover zone. A regression to the
    // dash-only target would strand clicks in the between-tick gap.
    renderRail(makeTurns(2));
    const tick = screen.getAllByRole("button")[0]!;
    expect(tick).toHaveClass("h-2");
    expect(tick).toHaveClass("w-5");
    expect(tick).toHaveClass("cursor-pointer");
  });

  it("highlights exactly the tick named by activeTurnId", () => {
    // The transcript resolves the active turn from the virtualizer's model
    // (correct even when that turn's row is windowed out of the DOM) and passes
    // its id in; the rail just reflects it.
    renderRail(makeTurns(3), "turn_1");
    const active = activeTicks();
    expect(active).toHaveLength(1);
    expect(active[0]).toHaveAccessibleName("Jump to: prompt number 1");
  });

  it("highlights no tick when activeTurnId is null", () => {
    renderRail(makeTurns(3), null);
    expect(activeTicks()).toHaveLength(0);
  });

  it("uses post-layout observer geometry to keep the active tick above the bottom fade", () => {
    const { container } = renderRail(makeTurns(3), "turn_1");
    const rail = container.querySelector(".turn-rail-fade") as HTMLDivElement;
    const activeTick = screen.getByLabelText("Jump to: prompt number 1");
    const scrollBy = vi.fn();
    Object.defineProperty(rail, "scrollBy", { configurable: true, value: scrollBy });

    expect(observers).toHaveLength(1);
    expect(observers[0]!.observe).toHaveBeenCalledWith(activeTick);

    emitIntersection(observers[0]!, activeTick, {
      rootTop: 0,
      rootBottom: 100,
      targetTop: 80,
      targetBottom: 90,
    });

    expect(scrollBy).toHaveBeenCalledWith({ top: 22, behavior: "smooth" });
  });

  it("ignores an observer callback queued before cleanup", () => {
    const { container, unmount } = renderRail(makeTurns(3), "turn_1");
    const rail = container.querySelector(".turn-rail-fade") as HTMLDivElement;
    const activeTick = screen.getByLabelText("Jump to: prompt number 1");
    const scrollBy = vi.fn();
    Object.defineProperty(rail, "scrollBy", { configurable: true, value: scrollBy });
    const staleObserver = observers[0]!;

    unmount();
    emitIntersection(staleObserver, activeTick, {
      rootTop: 0,
      rootBottom: 100,
      targetTop: 80,
      targetBottom: 90,
    });

    expect(scrollBy).not.toHaveBeenCalled();
  });

  it("retries active-tick correction after the user stops interacting", () => {
    const { container } = renderRail(makeTurns(3), "turn_1");
    const wrapper = container.firstElementChild as HTMLDivElement;
    const rail = container.querySelector(".turn-rail-fade") as HTMLDivElement;
    const activeTick = screen.getByLabelText("Jump to: prompt number 1");
    const scrollBy = vi.fn();
    Object.defineProperty(rail, "scrollBy", { configurable: true, value: scrollBy });

    fireEvent.mouseEnter(rail);
    emitIntersection(observers[0]!, activeTick, {
      rootTop: 0,
      rootBottom: 100,
      targetTop: 80,
      targetBottom: 90,
    });
    expect(scrollBy).not.toHaveBeenCalled();
    expect(observers[0]!.disconnect).not.toHaveBeenCalled();

    fireEvent.mouseLeave(wrapper);
    expect(observers).toHaveLength(2);
    emitIntersection(observers[1]!, activeTick, {
      rootTop: 0,
      rootBottom: 100,
      targetTop: 80,
      targetBottom: 90,
    });

    expect(scrollBy).toHaveBeenCalledWith({ top: 22, behavior: "smooth" });
  });

  it.each([false, true])(
    "only suppresses active tracking for focus-visible ticks: %s",
    (focusVisible) => {
      const { container } = renderRail(makeTurns(3), "turn_1");
      const wrapper = container.firstElementChild as HTMLDivElement;
      const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
      const focusedTick = screen.getByLabelText("Jump to: prompt number 0");
      const activeTick = screen.getByLabelText("Jump to: prompt number 1");
      vi.spyOn(focusedTick, "matches").mockReturnValue(focusVisible);
      rail.scrollBy = vi.fn();

      fireEvent.mouseEnter(rail);
      act(() => focusedTick.focus());
      fireEvent.click(focusedTick);
      fireEvent.mouseLeave(wrapper);
      expect(observers).toHaveLength(focusVisible ? 1 : 2);
      if (!focusVisible) {
        emitIntersection(observers[1]!, activeTick, {
          rootTop: 0,
          rootBottom: 100,
          targetTop: 80,
          targetBottom: 90,
        });
        expect(rail.scrollBy).toHaveBeenCalledWith({ top: 22, behavior: "smooth" });
      } else {
        act(() => focusedTick.blur());
        expect(observers).toHaveLength(2);
      }
    },
  );

  it("moves the highlight to the hovered tick, overriding the active one", () => {
    renderRail(makeTurns(3), "turn_0");
    fireEvent.mouseEnter(screen.getByLabelText("Jump to: prompt number 2"), {
      clientX: 10,
      clientY: 20,
    });
    const active = activeTicks();
    expect(active).toHaveLength(1);
    expect(active[0]).toHaveAccessibleName("Jump to: prompt number 2");
  });

  it("shows the hovered turn's preview when the cursor moves onto a tick", () => {
    renderRail(makeTurns(3));
    const ticks = screen.getAllByRole("button");
    // A genuine hover moves the cursor to a fresh position.
    fireEvent.mouseEnter(ticks[1]!, { clientX: 10, clientY: 20 });
    // The preview box renders the hovered turn's user text.
    const prompt = screen.getByText("prompt number 1");
    expect(prompt).toBeInTheDocument();
    expect(prompt.parentElement).toHaveClass("menu-surface");
  });

  it.each([false, true])("clears off-window and padding hover with active tick: %s", (active) => {
    vi.useFakeTimers();
    const { container } = renderRail(makeTurns(1000), active ? "turn_20" : null);
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    Object.defineProperty(document, "elementFromPoint", { configurable: true, value: () => rail });
    fireEvent.mouseEnter(rail);
    fireEvent.mouseEnter(screen.getByLabelText("Jump to: prompt number 20"), {
      clientX: 10,
      clientY: 20,
    });
    expect(screen.getByText("reply preview 20")).toBeInTheDocument();
    fireEvent.scroll(rail, { target: { scrollTop: 4000 } });
    expect(!!screen.queryByLabelText("Jump to: prompt number 20")).toBe(active);
    expect(screen.queryByText("reply preview 20")).not.toBeInTheDocument();

    fireEvent.mouseEnter(screen.getByLabelText("Jump to: prompt number 500"), {
      clientX: 10,
      clientY: 30,
    });
    expect(screen.getByText("reply preview 500")).toBeInTheDocument();
    fireEvent.scroll(rail);
    act(() => vi.advanceTimersByTime(120));
    expect(screen.queryByText("reply preview 500")).not.toBeInTheDocument();

    const pointerFocused = screen.getByLabelText("Jump to: prompt number 500");
    vi.spyOn(pointerFocused, "matches").mockReturnValue(false);
    act(() => pointerFocused.focus());
    expect(screen.getByText("reply preview 500")).toBeInTheDocument();
    fireEvent.scroll(rail);
    act(() => vi.advanceTimersByTime(120));
    expect(pointerFocused).toHaveFocus();
    expect(screen.queryByText("reply preview 500")).not.toBeInTheDocument();
  });

  it("keeps a keyboard preview when tab scrolling settles over padding", () => {
    vi.useFakeTimers();
    const { container } = renderRail(makeTurns(1000));
    const wrapper = container.firstElementChild as HTMLElement;
    const rail = container.querySelector<HTMLElement>(".turn-rail-fade")!;
    const elementFromPoint = vi.fn(() => rail);
    Object.defineProperty(document, "elementFromPoint", {
      configurable: true,
      value: elementFromPoint,
    });
    vi.spyOn(HTMLButtonElement.prototype, "matches").mockImplementation(function (
      this: HTMLButtonElement,
      selector,
    ) {
      return selector === ":focus-visible"
        ? this === document.activeElement
        : Element.prototype.matches.call(this, selector);
    });
    fireEvent.mouseEnter(rail);
    fireEvent.pointerMove(rail, { clientX: 1, clientY: 40 });
    fireEvent.scroll(rail, { target: { scrollTop: 4000 } });
    const tick = screen.getByLabelText("Jump to: prompt number 500");
    act(() => tick.focus());
    fireEvent.keyDown(tick, { key: "Tab", shiftKey: true });
    expect(rail.scrollTop).toBeLessThan(4000);
    const focused = screen.getByLabelText("Jump to: prompt number 499");
    expect(focused).toHaveFocus();
    expect(focused.matches(":focus-visible")).toBe(true);
    expect(screen.getByText("reply preview 499")).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(120));
    expect(elementFromPoint).toHaveBeenCalled();
    expect(focused).toHaveFocus();
    expect(screen.getByText("reply preview 499")).toBeInTheDocument();
    fireEvent.mouseLeave(wrapper);
    expect(screen.getByText("reply preview 499")).toBeInTheDocument();
    act(() => focused.blur());
    expect(screen.queryByText("reply preview 499")).not.toBeInTheDocument();
  });

  it("ignores a mouseenter at the same cursor position (scroll under a still cursor)", () => {
    // Scrolling drags ticks under a stationary cursor, firing mouseenter on
    // each with the SAME clientX/clientY. Those must not swap the preview —
    // only a real cursor move (different position) should.
    renderRail(makeTurns(3));
    const ticks = screen.getAllByRole("button");
    fireEvent.mouseEnter(ticks[0]!, { clientX: 10, clientY: 20 });
    expect(screen.getByText("prompt number 0")).toBeInTheDocument();

    // Same position → the scroll-induced enter on another tick is ignored, so
    // the preview stays on turn 0.
    fireEvent.mouseEnter(ticks[2]!, { clientX: 10, clientY: 20 });
    expect(screen.getByText("prompt number 0")).toBeInTheDocument();
    expect(screen.queryByText("prompt number 2")).not.toBeInTheDocument();

    // A real move (different position) updates the preview again.
    fireEvent.mouseEnter(ticks[2]!, { clientX: 10, clientY: 40 });
    expect(screen.getByText("prompt number 2")).toBeInTheDocument();
  });

  it("shows the preview on keyboard focus and clears it on blur", () => {
    // Keyboard users reach ticks via Tab: onFocus opens the preview, and
    // blurring the tick must close it so tabbing away doesn't strand a stale
    // preview on screen.
    renderRail(makeTurns(3));
    const ticks = screen.getAllByRole("button");
    fireEvent.focus(ticks[1]!);
    expect(screen.getByText("prompt number 1")).toBeInTheDocument();

    fireEvent.blur(ticks[1]!);
    expect(screen.queryByText("prompt number 1")).not.toBeInTheDocument();
  });

  it("a tick's blur doesn't clear a preview owned by another tick", () => {
    // The blur handler only clears when the blurring tick still owns the
    // preview, so a late blur from a previously-focused tick can't wipe the
    // preview a newer focus just opened.
    renderRail(makeTurns(3));
    const ticks = screen.getAllByRole("button");
    fireEvent.focus(ticks[0]!);
    fireEvent.focus(ticks[2]!);
    expect(screen.getByText("prompt number 2")).toBeInTheDocument();

    // Stale blur from the first tick — the preview is now turn 2's, so it stays.
    fireEvent.blur(ticks[0]!);
    expect(screen.getByText("prompt number 2")).toBeInTheDocument();
  });

  it("makes the rail interactive immediately", () => {
    const { container } = renderRail(makeTurns(3));
    const rail = container.querySelector(".turn-rail-fade")!;
    expect(rail).toHaveClass("pointer-events-auto");
  });

  it("does not page history during automatic rail movement", () => {
    const loadMore = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container } = render(
      <TurnRail turns={makeTurns(50)} hasMoreHistory loadingMoreHistory={false} />,
    );
    const rail = container.querySelector(".turn-rail-fade")!;
    fireEvent.scroll(rail, { target: { scrollTop: 10 } });
    fireEvent.scroll(rail, { target: { scrollTop: 0 } });
    expect(loadMore).not.toHaveBeenCalled();

    fireEvent.mouseEnter(rail);
    fireEvent.scroll(rail, { target: { scrollTop: 20 } });
    expect(loadMore).not.toHaveBeenCalled();
    fireEvent.scroll(rail, { target: { scrollTop: 10 } });
    expect(loadMore).toHaveBeenCalledOnce();
  });

  it("pages on upward scrolling while a rail tick has keyboard focus", () => {
    const loadMore = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container } = render(
      <TurnRail turns={makeTurns(50)} hasMoreHistory loadingMoreHistory={false} />,
    );
    const rail = container.querySelector(".turn-rail-fade")!;
    fireEvent.scroll(rail, { target: { scrollTop: 100 } });
    act(() => screen.getAllByRole("button")[0]!.focus());
    fireEvent.scroll(rail, { target: { scrollTop: 20 } });
    expect(loadMore).toHaveBeenCalledOnce();
  });

  it("pages on an upward wheel gesture even when the rail cannot scroll", () => {
    const loadMore = vi.spyOn(useChatStore.getState(), "loadMoreHistory").mockResolvedValue();
    const { container } = render(
      <TurnRail turns={makeTurns(3)} hasMoreHistory loadingMoreHistory={false} />,
    );
    const rail = container.querySelector(".turn-rail-fade")!;
    fireEvent.wheel(rail, { deltaY: 100 });
    expect(loadMore).not.toHaveBeenCalled();
    fireEvent.wheel(rail, { deltaY: -100 });
    expect(loadMore).toHaveBeenCalledOnce();
  });

  it("stays visible and interactive while older history loads", () => {
    const { container } = render(
      <TurnRail turns={makeTurns(3)} hasMoreHistory={true} loadingMoreHistory={true} />,
    );
    const rail = container.querySelector(".turn-rail-fade")!;
    expect(rail).toHaveClass("pointer-events-auto");
    expect(rail.parentElement).not.toHaveClass("opacity-0");
  });
});
