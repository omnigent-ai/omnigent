import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { Profiler, StrictMode } from "react";
import type * as StickToBottomModule from "use-stick-to-bottom";
import { afterEach, expect, it, vi } from "vitest";
import type * as ChatBubblePartsModule from "./chatBubbleParts";
import type * as ReactVirtualModule from "@tanstack/react-virtual";
import type { Bubble } from "@/lib/renderItems";
import { useChatStore } from "@/store/chatStore";
import { type TranscriptGeometry, VirtualBubbleList } from "./Transcript";

const virtualizerState = vi.hoisted(() => ({
  current: null as ReturnType<typeof ReactVirtualModule.useVirtualizer> | null,
}));
vi.mock("@tanstack/react-virtual", async (importOriginal) => {
  const original = await importOriginal<typeof ReactVirtualModule>();
  return {
    ...original,
    useVirtualizer: (...args: Parameters<typeof original.useVirtualizer>) => {
      const instance = original.useVirtualizer(...args);
      virtualizerState.current = instance;
      return instance;
    },
  };
});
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
const gap = 24;
const bubbles = (session: string) =>
  Array.from({ length: 100 }, (_, index): Bubble => ({
    kind: "user",
    itemId: `${session}-${index}`,
    content: [{ type: "input_text", text: `${session} message ${index}` }],
  }));

function makeScroller(height = rowHeight) {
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
            count * height +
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

function stubRowRects(height = rowHeight) {
  const originalRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    if (this.hasAttribute("data-bubble-key")) return { height } as DOMRect;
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
      loadingMoreHistory={false}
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

it("holds the top row while a full page of older rows is measured", async () => {
  stubRowRects();
  const scrollEl = makeScroller();
  const items = bubbles("history");
  const view = render(transcript(scrollEl, "history", items), { container: scrollEl });
  await act(async () => {});
  const anchor = topVisibleRow(scrollEl);
  expect(anchor).toEqual({ key: "user:history-0", offset: 0 });
  view.rerender(transcript(scrollEl, "history", [...bubbles("older").slice(0, 20), ...items]));
  await act(async () => {});
  fireEvent.scroll(scrollEl);
  await act(async () => {});
  expect(topVisibleRow(scrollEl)).toEqual(anchor);
});

it.each([
  { action: "return to bottom", isAtBottom: true, messageId: undefined, follows: true },
  { action: "scroll up", isAtBottom: false, messageId: undefined, follows: false },
  { action: "open a deep link", isAtBottom: true, messageId: "older-1", follows: false },
])("respects $action when older history arrives", async ({ isAtBottom, messageId, follows }) => {
  stubRowRects();
  const scrollEl = makeScroller();
  const items = bubbles("late");
  const view = render(transcript(scrollEl, "late", items, messageId), { container: scrollEl });
  await act(async () => {});
  scrollEl.scrollTop = scrollEl.scrollHeight - viewport - 1;
  fireEvent.scroll(scrollEl);
  await act(async () => {});
  scrollEl.scrollTop = scrollEl.scrollHeight - viewport - 1;
  lock.state.isAtBottom = isAtBottom;
  lock.state.escapedFromLock = true;
  const page = [...bubbles("older").slice(0, 20), ...items];
  view.rerender(transcript(scrollEl, "late", page, messageId));
  await act(async () => {});
  expect(lock.state.isAtBottom).toBe(follows);
  expect(lock.state.escapedFromLock).toBe(!follows);
  if (follows) expect(scrollEl.scrollHeight - viewport - scrollEl.scrollTop).toBe(1);
});

it.each([100, 120])(
  "starts a prepend at the top of a short transcript (%ipx rows)",
  async (height) => {
    stubRowRects(height);
    const scrollEl = makeScroller(height);
    const items = bubbles("short-page").slice(0, 1);
    const firstRows: string[] = [];
    const capture = () => {
      const first = scrollEl.querySelector<HTMLElement>("[data-bubble-key]");
      if (first) firstRows.push(first.dataset.bubbleKey!);
    };
    const renderList = (rows: Bubble[]) => (
      <Profiler id="short-page" onRender={capture}>
        {transcript(scrollEl, "short-page", rows)}
      </Profiler>
    );
    const view = render(renderList(items), { container: scrollEl });
    await act(async () => {});
    expect(scrollEl.scrollHeight).toBe(viewport);
    expect(scrollEl.scrollTop).toBe(0);
    firstRows.length = 0;
    const page = [...bubbles("older").slice(0, 3), ...items];
    view.rerender(renderList(page));
    await act(async () => {});
    expect(firstRows[0]).toBe("user:older-0");
    expect(scrollEl.scrollTop).toBe(Math.max(0, page.length * (height + gap) - gap - viewport));
    expect(lock.state.isAtBottom).toBe(false);
    expect(lock.state.escapedFromLock).toBe(true);
  },
);

it("mounts every row of a conversation that measures shorter than its viewport", async () => {
  const shortRow = 40;
  stubRowRects(shortRow);
  const scrollEl = makeScroller(shortRow);
  const items = bubbles("short").slice(0, 4);
  useChatStore.setState({ conversationId: "short" });
  render(transcript(scrollEl, "short", items), { container: scrollEl });
  await act(async () => {});
  expect(scrollEl.querySelectorAll("[data-bubble-key]")).toHaveLength(items.length);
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

it("keeps the last row mounted as tall rows replace estimates before the first scroll", async () => {
  const height = 4000;
  stubRowRects(height);
  const scrollEl = makeScroller(height);
  const items = bubbles("tall").slice(0, 24);
  useChatStore.setState({ conversationId: "tall" });
  const view = render(transcript(scrollEl, "tall", []), { container: scrollEl });
  const mounts = recordMounts(scrollEl);
  view.rerender(transcript(scrollEl, "tall", items));
  await act(async () => {});
  act(() => fireEvent.scroll(scrollEl));
  await act(async () => {});

  const mounted = mounts();
  expect(mounted).not.toContain("user:tall-17");
  expect(mounted).not.toContain("user:tall-18");
  expect(mounted.filter((key) => key === "user:tall-23")).toHaveLength(1);
  expect(scrollEl.querySelector('[data-bubble-key="user:tall-23"]')).not.toBeNull();
  expect(scrollEl.scrollHeight - scrollEl.clientHeight - scrollEl.scrollTop).toBeLessThanOrEqual(2);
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
  // Only two rows mount past the viewport.
  expect(new Set(keys).size).toBeLessThanOrEqual(Math.ceil(viewport / (rowHeight + gap)) + 2);
  expect(keys).toContain("user:hydrating-99");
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

it("tells the bottom lock about virtualizer measurement corrections", async () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  stubRowRects();
  const scrollEl = makeScroller();
  const rawScroll = vi.spyOn(scrollEl, "scrollTo");
  const writes: number[] = [];
  Object.defineProperty(lock.state, "scrollTop", {
    configurable: true,
    get: () => scrollEl.scrollTop,
    set: (value: number) => {
      writes.push(value);
      scrollEl.scrollTop = value;
    },
  });
  useChatStore.setState({ conversationId: "measurement-lock" });
  render(transcript(scrollEl, "measurement-lock", bubbles("measurement-lock")), {
    container: scrollEl,
  });
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});
  act(() => {
    scrollEl.scrollTop -= 100;
    fireEvent.scroll(scrollEl);
    scrollEl.scrollTop += 100;
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {});
  const row = scrollEl.querySelector<HTMLElement>("[data-bubble-key]")!;
  const virtualizer = virtualizerState.current!;
  virtualizer.scrollOffset = scrollEl.scrollTop;
  virtualizer.scrollDirection = "forward";
  rawScroll.mockClear();
  writes.length = 0;
  const before = scrollEl.scrollTop;
  await act(async () => {
    virtualizer.resizeItem(Number(row.dataset.index), 100);
  });
  expect(rawScroll).not.toHaveBeenCalled();
  // A 140px row remeasured at 100px shifts everything below it by 40px; the
  // lock's write must be exactly that correction, not a nudge of any other size.
  expect(writes).toEqual([before - 40]);
});

it("repins a transient clamp from a code block replacement only while following", async () => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  stubRowRects();
  const scrollEl = makeScroller();
  useChatStore.setState({ conversationId: "code-replacement" });
  render(transcript(scrollEl, "code-replacement", bubbles("code-replacement")), {
    container: scrollEl,
  });
  await act(async () => {});
  act(() => vi.advanceTimersByTime(50));
  await act(async () => {});

  const block = document.createElement("div");
  block.dataset.streamdown = "code-block";
  const placeholder = document.createElement("div");
  block.append(placeholder);
  await act(async () => {
    scrollEl
      .querySelectorAll("[data-bubble-key]")
      .item(scrollEl.querySelectorAll("[data-bubble-key]").length - 1)
      .append(block);
  });
  act(() => {
    scrollEl.scrollTop = scrollEl.scrollHeight - viewport - 1;
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {});
  const bottom = scrollEl.scrollHeight - viewport - 1;
  act(() => {
    scrollEl.scrollTop = bottom;
    fireEvent.scroll(scrollEl);
  });
  expect(scrollEl.scrollTop).toBe(bottom);

  await act(async () => {
    placeholder.remove();
    // Simulate the browser clamping during a transient shrink before the replacement mounts.
    scrollEl.scrollTop = bottom - 3;
    block.append(document.createElement("div"));
  });
  expect(scrollEl.scrollTop).toBe(bottom);

  act(() => {
    scrollEl.scrollTop = bottom - 100;
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {
    block.replaceChildren(document.createElement("div"));
  });
  expect(scrollEl.scrollTop).toBe(bottom - 100);

  act(() => {
    scrollEl.scrollTop = bottom;
    fireEvent.scroll(scrollEl);
  });
  lock.state.isAtBottom = false;
  lock.state.escapedFromLock = true;
  await act(async () => {
    block.replaceChildren(document.createElement("div"));
    scrollEl.scrollTop = bottom - 100;
  });
  expect(scrollEl.scrollTop).toBe(bottom - 100);

  // A replacement that changes the final bottom must not repin: the reader
  // keeps the clamped position instead of one measured against the old height.
  act(() => {
    lock.state.isAtBottom = true;
    lock.state.escapedFromLock = false;
    scrollEl.scrollTop = bottom;
    fireEvent.scroll(scrollEl);
  });
  await act(async () => {
    block.firstChild!.remove();
    // Simulate the browser clamping during a transient shrink before the replacement mounts.
    scrollEl.scrollTop = bottom - 3;
    // Grow the sizer so the replacement's final bottom differs from the saved one.
    const wrapper = scrollEl.firstElementChild as HTMLElement;
    wrapper.style.paddingBottom = `${parseFloat(wrapper.style.paddingBottom) + 120}px`;
    block.append(document.createElement("div"));
  });
  expect(scrollEl.scrollTop).toBe(bottom - 3);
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
