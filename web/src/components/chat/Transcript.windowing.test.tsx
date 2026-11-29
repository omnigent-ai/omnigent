import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { StrictMode } from "react";
import type * as StickToBottomModule from "use-stick-to-bottom";
import { afterEach, expect, it, vi } from "vitest";
import type * as ChatBubblePartsModule from "./chatBubbleParts";
import type { Bubble } from "@/lib/renderItems";
import { useChatStore } from "@/store/chatStore";
import { type TranscriptGeometry, VirtualBubbleList } from "./Transcript";

vi.unmock("@tanstack/react-virtual");
vi.mock("./chatBubbleParts", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatBubblePartsModule>()),
  BubbleView: () => <div />,
}));

const lock = {
  state: { isAtBottom: true, escapedFromLock: false, scrollTop: 0 },
  stopScroll: vi.fn(),
  scrollToBottom: vi.fn(),
};
vi.mock("use-stick-to-bottom", async (importOriginal) => ({
  ...(await importOriginal<typeof StickToBottomModule>()),
  useStickToBottomContext: () => lock,
}));

const viewport = 500;
const rowHeight = 140;
const gap = 16;
const bubbles = (session: string) =>
  Array.from({ length: 100 }, (_, index): Bubble => ({
    kind: "user",
    itemId: `${session}-${index}`,
    content: [{ type: "input_text", text: `${session} message ${index}` }],
  }));

function makeScroller() {
  const scrollEl = document.createElement("div");
  scrollEl.dataset.testScroller = "";
  document.body.append(scrollEl);
  let top = 0;
  Object.defineProperties(scrollEl, {
    clientHeight: { value: viewport },
    offsetHeight: { value: viewport },
    offsetWidth: { value: 800 },
    scrollHeight: {
      get: () => {
        const wrapper = scrollEl.firstElementChild as HTMLElement | null;
        if (!wrapper) return viewport;
        const count = wrapper.querySelectorAll("[data-bubble-key]").length;
        return Math.max(
          viewport,
          parseFloat(wrapper.style.paddingTop) +
            parseFloat(wrapper.style.paddingBottom) +
            count * rowHeight +
            Math.max(0, count - 1) * gap,
        );
      },
    },
    scrollTop: {
      get: () => top,
      set: (value: number) => {
        top = Math.max(0, Math.min(value, scrollEl.scrollHeight - viewport));
      },
    },
  });
  Object.defineProperty(lock.state, "scrollTop", {
    configurable: true,
    get: () => scrollEl.scrollTop,
    set: (value: number) => {
      scrollEl.scrollTop = value;
    },
  });
  scrollEl.getBoundingClientRect = () => ({ top: 0, height: viewport, width: 800 }) as DOMRect;
  scrollEl.scrollTo = (options) => {
    if (typeof options === "object" && options.top !== undefined) scrollEl.scrollTop = options.top;
  };
  return scrollEl;
}

function stubRowRects() {
  const originalRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    if (this.hasAttribute("data-bubble-key")) return { height: rowHeight } as DOMRect;
    if (this.parentElement?.hasAttribute("data-test-scroller"))
      return { top: -this.parentElement.scrollTop } as DOMRect;
    return originalRect.call(this);
  });
}

function transcript(
  scrollEl: HTMLElement | null,
  conversationId: string,
  items: Bubble[],
  messageId?: string,
  onGeometryChange: (geometry: TranscriptGeometry) => void = vi.fn(),
) {
  return (
    <VirtualBubbleList
      bubbles={items}
      scrollEl={scrollEl}
      lastAssistantIndex={-1}
      showsWorking={false}
      sessionIdle
      conversationId={conversationId}
      hasTasks={false}
      disableVirtualization={false}
      messageId={messageId}
      onGeometryChange={onGeometryChange}
    />
  );
}

function recordMounts(scrollEl: HTMLElement) {
  const keys: string[] = [];
  const record = (records: MutationRecord[]) => {
    for (const mutation of records) {
      for (const node of mutation.addedNodes) {
        if (!(node instanceof HTMLElement)) continue;
        for (const element of [node, ...node.querySelectorAll<HTMLElement>("[data-bubble-key]")]) {
          if (element.dataset.bubbleKey) keys.push(element.dataset.bubbleKey);
        }
      }
    }
  };
  const observer = new MutationObserver(record);
  observer.observe(scrollEl, { childList: true, subtree: true });
  return () => {
    record(observer.takeRecords());
    observer.disconnect();
    return keys;
  };
}

function topVisibleRow(scrollEl: HTMLElement) {
  const rows = [...scrollEl.querySelectorAll<HTMLElement>("[data-bubble-key]")];
  const paddingTop = parseFloat(rows[0]!.parentElement!.style.paddingTop);
  const index = rows.findIndex(
    (_, i) => paddingTop + i * (rowHeight + gap) + rowHeight > scrollEl.scrollTop,
  );
  return {
    key: rows[index]!.dataset.bubbleKey,
    offset: paddingTop + index * (rowHeight + gap) - scrollEl.scrollTop,
  };
}

afterEach(() => {
  cleanup();
  document.querySelectorAll("[data-test-scroller]").forEach((element) => element.remove());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  useChatStore.setState({ conversationId: null });
  lock.state = { isAtBottom: true, escapedFromLock: false, scrollTop: 0 };
});

it("mounts the incoming bottom first, and returns to a saved middle anchor", async () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  stubRowRects();
  const scrollEl = makeScroller();
  const a = bubbles("switch-a");
  const b = bubbles("switch-b");
  useChatStore.setState({ conversationId: "switch-a" });
  const view = render(transcript(scrollEl, "switch-a", a), { container: scrollEl });
  // Let the initial bottom pin finish, then save a reader's position in A.
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  act(() => {
    scrollEl.scrollTop = 50 * (280 + gap);
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {});
  act(() => fireEvent.scroll(scrollEl));
  const anchor = topVisibleRow(scrollEl);
  act(() => useChatStore.setState({ conversationId: "switch-b" }));
  let mounts = recordMounts(scrollEl);
  view.rerender(transcript(scrollEl, "switch-b", b));
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  const bKeys = mounts();
  expect(bKeys.length).toBeGreaterThan(0);
  expect(
    bKeys.every((key) => key.startsWith("user:switch-b-") && Number(key.split("-").at(-1)) > 85),
  ).toBe(true);
  expect(scrollEl.scrollHeight - viewport - scrollEl.scrollTop).toBeLessThanOrEqual(2);
  expect(lock.state.isAtBottom).toBe(true);
  expect(lock.state.escapedFromLock).toBe(false);

  act(() => useChatStore.setState({ conversationId: "switch-a" }));
  mounts = recordMounts(scrollEl);
  view.rerender(transcript(scrollEl, "switch-a", a));
  await act(async () => {});
  const aKeys = mounts();
  expect(aKeys.length).toBeGreaterThan(0);
  const anchorIndex = Number(anchor.key!.split("-").at(-1));
  expect(
    aKeys.every(
      (key) =>
        key.startsWith("user:switch-a-") &&
        Math.abs(Number(key.split("-").at(-1)) - anchorIndex) < 15,
    ),
  ).toBe(true);
  expect(topVisibleRow(scrollEl)).toEqual(anchor);

  // A prepend preserves the same row and displacement, even after a restored switch.
  act(() => {
    fireEvent.wheel(scrollEl);
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {});
  const beforePrepend = topVisibleRow(scrollEl);
  const earlier = bubbles("older").slice(0, 3);
  view.rerender(transcript(scrollEl, "switch-a", [...earlier, ...a]));
  await act(async () => {});
  expect(topVisibleRow(scrollEl)).toEqual(beforePrepend);

  // Return before B's restore frames run; neither B's frames nor measurements may pull A away.
  act(() => fireEvent.scroll(scrollEl));
  act(() => useChatStore.setState({ conversationId: "switch-b" }));
  view.rerender(transcript(scrollEl, "switch-b", b));
  act(() => useChatStore.setState({ conversationId: "switch-a" }));
  view.rerender(transcript(scrollEl, "switch-a", [...earlier, ...a]));
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  expect(topVisibleRow(scrollEl)).toEqual(beforePrepend);
});

it("leaves bottom-following to the scroll lock when late row measurements consume spacer height", async () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  const observers: { callback: ResizeObserverCallback; nodes: Set<Element> }[] = [];
  vi.stubGlobal(
    "ResizeObserver",
    class {
      nodes = new Set<Element>();
      constructor(callback: ResizeObserverCallback) {
        observers.push({ callback, nodes: this.nodes });
      }
      observe(node: Element) {
        this.nodes.add(node);
      }
      unobserve(node: Element) {
        this.nodes.delete(node);
      }
      disconnect() {
        this.nodes.clear();
      }
    },
  );
  stubRowRects();
  const scrollEl = makeScroller();
  useChatStore.setState({ conversationId: "late-measure" });
  const items = bubbles("late-measure");
  const view = render(transcript(scrollEl, "late-measure", items), { container: scrollEl });
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  act(() => fireEvent.scroll(scrollEl));
  await act(async () => {});
  act(() => {
    scrollEl.scrollTop = scrollEl.scrollHeight - viewport - 1;
    fireEvent.scroll(scrollEl);
  });
  const bottom = scrollEl.scrollTop;
  const row = scrollEl.querySelector<HTMLElement>("[data-bubble-key]")!;
  const resize = (height: number) => {
    vi.spyOn(row, "getBoundingClientRect").mockReturnValue({ height } as DOMRect);
    act(() => {
      for (const observer of observers) {
        if (observer.nodes.has(row)) {
          observer.callback(
            [
              { target: row, borderBoxSize: [{ blockSize: height }] },
            ] as unknown as ResizeObserverEntry[],
            {} as ResizeObserver,
          );
        }
      }
    });
  };
  // The spacer grows by the row's shrink, so the physical scroll height stays unchanged.
  resize(rowHeight - 3);
  await act(async () => {});
  expect(scrollEl.scrollTop).toBe(bottom);
  expect(scrollEl.scrollHeight - viewport - scrollEl.scrollTop).toBeLessThanOrEqual(1);

  lock.state.isAtBottom = false;
  lock.state.escapedFromLock = true;
  view.rerender(transcript(scrollEl, "late-measure", items));
  act(() => {
    scrollEl.scrollTop -= 20;
    fireEvent.scroll(scrollEl);
    scrollEl.scrollTop += 1;
    fireEvent.scroll(scrollEl);
  });
  const escaped = scrollEl.scrollTop;
  resize(rowHeight - 5);
  await act(async () => {});
  expect(scrollEl.scrollTop).toBe(escaped - 2);
});

it("mounts the bottom when a scroll element attaches after an empty initial render", () => {
  stubRowRects();
  const scrollEl = makeScroller();
  const items = bubbles("cold");
  useChatStore.setState({ conversationId: "cold" });
  const view = render(<StrictMode>{transcript(null, "cold", items)}</StrictMode>, {
    container: scrollEl,
  });
  expect(scrollEl.querySelector("[data-bubble-key]")).toBeNull();
  const mounts = recordMounts(scrollEl);
  view.rerender(<StrictMode>{transcript(scrollEl, "cold", items)}</StrictMode>);
  const keys = mounts();
  expect(keys.length).toBeGreaterThan(0);
  expect(keys.every((key) => Number(key.split("-").at(-1)) > 85)).toBe(true);
});

it("waits for rows before restoring an initially empty conversation", async () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  stubRowRects();
  const scrollEl = makeScroller();
  useChatStore.setState({ conversationId: "hydrating" });
  const view = render(transcript(scrollEl, "hydrating", []), { container: scrollEl });
  const mounts = recordMounts(scrollEl);
  view.rerender(transcript(scrollEl, "hydrating", bubbles("hydrating")));
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  const keys = mounts();
  expect(keys.length).toBeGreaterThan(0);
  expect(keys.every((key) => Number(key.split("-").at(-1)) > 85)).toBe(true);
  expect(scrollEl.scrollHeight - viewport - scrollEl.scrollTop).toBeLessThanOrEqual(2);

  act(() => {
    scrollEl.scrollTop = 50 * (280 + gap);
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {});
  act(() => fireEvent.scroll(scrollEl));
  const anchor = topVisibleRow(scrollEl);
  act(() => useChatStore.setState({ conversationId: "hydrating-away" }));
  view.rerender(transcript(scrollEl, "hydrating-away", bubbles("hydrating-away")));
  act(() => useChatStore.setState({ conversationId: "hydrating" }));
  view.rerender(transcript(scrollEl, "hydrating", []));
  await act(async () => {});
  act(() => vi.advanceTimersByTime(100));
  act(() => fireEvent.scroll(scrollEl));
  view.rerender(transcript(scrollEl, "hydrating", bubbles("hydrating")));
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  expect(topVisibleRow(scrollEl)).toEqual(anchor);
});

it("keeps bottom lock while a deep-link target is not loaded", async () => {
  stubRowRects();
  const scrollEl = makeScroller();
  useChatStore.setState({ conversationId: "missing-link-a" });
  const view = render(transcript(scrollEl, "missing-link-a", bubbles("missing-link-a")), {
    container: scrollEl,
  });
  lock.state.isAtBottom = false;
  lock.state.escapedFromLock = true;
  act(() => useChatStore.setState({ conversationId: "missing-link-b" }));
  const mounts = recordMounts(scrollEl);
  view.rerender(transcript(scrollEl, "missing-link-b", bubbles("missing-link-b"), "not-loaded"));
  await act(async () => {});
  const keys = mounts();
  expect(keys.length).toBeGreaterThan(0);
  expect(keys.every((key) => Number(key.split("-").at(-1)) > 85)).toBe(true);
  expect(lock.state.isAtBottom).toBe(true);
  expect(lock.state.escapedFromLock).toBe(false);
  expect(scrollEl.scrollHeight - viewport - scrollEl.scrollTop).toBeLessThanOrEqual(2);
});

it("does not replay an outgoing message jump in the incoming conversation", async () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  stubRowRects();
  const scrollEl = makeScroller();
  const onGeometryChange = vi.fn<(geometry: TranscriptGeometry) => void>();
  useChatStore.setState({ conversationId: "jump-a" });
  const view = render(
    transcript(scrollEl, "jump-a", bubbles("jump-a").slice(0, 55), undefined, onGeometryChange),
    { container: scrollEl },
  );
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  act(() => {
    expect(onGeometryChange.mock.lastCall![0].scrollToItem("jump-a-50")).toBe(true);
  });
  expect(vi.getTimerCount()).toBeGreaterThan(0);
  act(() => useChatStore.setState({ conversationId: "jump-b" }));
  const mounts = recordMounts(scrollEl);
  const scroll = vi.spyOn(scrollEl, "scrollTo");
  view.rerender(transcript(scrollEl, "jump-b", bubbles("jump-b"), undefined, onGeometryChange));
  await act(async () => {});
  act(() => vi.advanceTimersByTime(200));
  await act(async () => {});
  const keys = mounts();
  const writtenOffsets = scroll.mock.calls.map(([value]) => {
    const options = value as number | ScrollToOptions;
    return typeof options === "number" ? options : options.top;
  });
  expect(
    writtenOffsets.every(
      (offset) => offset !== undefined && offset > scrollEl.scrollHeight - 2 * viewport,
    ),
  ).toBe(true);
  expect(keys.length).toBeGreaterThan(0);
  expect(keys.every((key) => Number(key.split("-").at(-1)) > 85)).toBe(true);
  expect(scrollEl.scrollHeight - viewport - scrollEl.scrollTop).toBeLessThanOrEqual(2);
});

it("mounts a loaded deep-link target on the first switch commit", async () => {
  stubRowRects();
  const scrollEl = makeScroller();
  useChatStore.setState({ conversationId: "link-a" });
  const view = render(
    <StrictMode>{transcript(scrollEl, "link-a", bubbles("link-a"))}</StrictMode>,
    { container: scrollEl },
  );
  act(() => useChatStore.setState({ conversationId: "link-b" }));
  const mounts = recordMounts(scrollEl);
  view.rerender(
    <StrictMode>{transcript(scrollEl, "link-b", bubbles("link-b"), "link-b-50")}</StrictMode>,
  );
  await act(async () => {});
  const keys = mounts();
  expect(keys).toContain("user:link-b-50");
  expect(keys.every((key) => Math.abs(Number(key.split("-").at(-1)) - 50) < 15)).toBe(true);
  expect(lock.state.escapedFromLock).toBe(true);
  expect(scrollEl.scrollTop).toBeGreaterThan(10_000);
});
