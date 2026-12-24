import { createRef } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { setEmbedRoot } from "@/lib/host";
import { SelectionPopup, SelectionPopupActions } from "./SelectionPopup";

afterEach(() => {
  cleanup();
  setEmbedRoot(null);
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([true, false])("portals outside the transcript (embedded: %s)", (embedded) => {
  const containerRef = createRef<HTMLDivElement>();
  const onReply = vi.fn();
  const { container } = render(
    <>
      <div ref={containerRef}>Selected message</div>
      <SelectionPopup containerRef={containerRef} onReply={onReply} />
    </>,
  );
  if (embedded) setEmbedRoot(container);

  const range = document.createRange();
  range.selectNodeContents(containerRef.current!);
  range.getBoundingClientRect = () => new DOMRect(10, 30, 80, 20);
  window.getSelection()!.addRange(range);
  fireEvent(document, new Event("selectionchange"));

  const reply = screen.getByRole("button", { name: "Reply" });
  expect(reply.parentElement?.parentElement).toBe(embedded ? container : document.body);
  expect(reply.parentElement).toHaveStyle({ position: "fixed", left: "50px", top: "30px" });
  fireEvent.click(reply);
  expect(onReply).toHaveBeenCalledExactlyOnceWith("Selected message");
  expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
});

function renderTouchSelection(rect: DOMRect) {
  vi.spyOn(window, "matchMedia").mockImplementation(
    (query: string) =>
      ({
        matches: query === "(pointer: coarse)",
        media: query,
        addEventListener: () => {},
        removeEventListener: () => {},
      }) as unknown as MediaQueryList,
  );
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(44);
  const containerRef = createRef<HTMLDivElement>();
  const onReply = vi.fn();
  render(
    <>
      <div ref={containerRef}>Selected message</div>
      <SelectionPopup containerRef={containerRef} onReply={onReply} />
    </>,
  );

  const range = document.createRange();
  range.selectNodeContents(containerRef.current!);
  range.getBoundingClientRect = () => rect;
  window.getSelection()!.addRange(range);
  fireEvent(document, new Event("selectionchange"));
  return onReply;
}

it("leaves room for the iPhone menu below the selection and passes the selected text to Reply", () => {
  const rect = new DOMRect(10, 280, 380, 52);
  const onReply = renderTouchSelection(rect);
  const reply = screen.getByRole("button", { name: "Reply" });
  // On iPhone the handle and menu together reached 59px below this two-line selection.
  const top = parseFloat(reply.parentElement!.style.top);
  expect(top).toBeGreaterThan(rect.bottom + 59);
  expect(top + 44).toBeLessThanOrEqual(window.innerHeight);
  fireEvent.click(reply);
  expect(onReply).toHaveBeenCalledExactlyOnceWith("Selected message");
  expect(window.getSelection()!.isCollapsed).toBe(true);
});

it("switches to the roomier side as the selection scrolls even when both sides fit", () => {
  const rect = new DOMRect(26, 441, 386, 49);
  renderTouchSelection(rect);
  const row = screen.getByRole("button", { name: "Reply" }).parentElement!;
  expect(parseFloat(row.style.top) + 44).toBeLessThan(rect.top - 59);

  rect.y = 280;
  fireEvent.scroll(document);
  expect(parseFloat(row.style.top)).toBeGreaterThan(rect.bottom + 59);
});

it("moves above the selection when the visible viewport shrinks", () => {
  const viewport = Object.assign(new EventTarget(), { offsetTop: 40, height: 760 });
  vi.stubGlobal("visualViewport", viewport);
  const rect = new DOMRect(10, 320, 280, 170);
  renderTouchSelection(rect);
  const row = screen.getByRole("button", { name: "Reply" }).parentElement!;
  expect(parseFloat(row.style.top)).toBeGreaterThan(rect.bottom);
  viewport.height = 500;
  act(() => {
    viewport.dispatchEvent(new Event("resize"));
  });
  const top = parseFloat(row.style.top);
  expect(top).toBeGreaterThanOrEqual(viewport.offsetTop);
  expect(top + 44).toBeLessThan(rect.top - 59);
});

it("keeps actions visible within the iOS shell's taller viewport with floating keyboard controls", () => {
  // WebKit reports 685 while the native shell keeps the app 834 tall.
  const listeners = new Set<() => void>();
  let nativeHeight = 834;
  vi.stubGlobal("visualViewport", Object.assign(new EventTarget(), { offsetTop: 0, height: 685 }));
  vi.stubGlobal("innerHeight", 834);
  vi.stubGlobal("omnigentNative", {
    kind: "ios",
    getKeyboardViewport: () => ({ width: window.innerWidth, height: nativeHeight }),
    onKeyboardViewportChanged: (callback: () => void) => {
      listeners.add(callback);
      return () => listeners.delete(callback);
    },
  });
  renderTouchSelection(new DOMRect(10, 710, 280, 24));
  const row = screen.getByRole("button", { name: "Reply" }).parentElement!;
  expect(parseFloat(row.style.top) + 44).toBeLessThanOrEqual(834);

  nativeHeight = 700;
  act(() => listeners.forEach((listener) => listener()));
  expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
});

it("keeps actions visible for a screen-spanning selection until it scrolls out of view", () => {
  const rect = new DOMRect(10, 120, 280, 1000);
  renderTouchSelection(rect);
  const row = screen.getByRole("button", { name: "Reply" }).parentElement!;
  // The row just fits above the selection until the transcript scrolls.
  expect(parseFloat(row.style.top)).toBeGreaterThanOrEqual(8);
  expect(parseFloat(row.style.top) + 44).toBeLessThan(rect.top - 59);
  rect.y = 20;
  fireEvent.scroll(document);
  const top = parseFloat(row.style.top);
  expect(top).toBeGreaterThan(rect.top);
  expect(top + 44).toBeLessThan(window.innerHeight);
  rect.y = -1200;
  fireEvent.scroll(document);
  expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
});

it.each([
  { edge: "left", x: 20, left: "108px" },
  { edge: "right", x: 1000, left: "916px" },
])("keeps the buttons on screen for a selection at the viewport's $edge edge", ({ x, left }) => {
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(200);
  render(<SelectionPopupActions position={{ x, y: 80 }} onReply={() => undefined} />);
  expect(window.innerWidth).toBe(1024);
  expect(screen.getByRole("button", { name: "Reply" }).parentElement).toHaveStyle({ left });
});

it("shows the actions above a given point for a selection tracked elsewhere", () => {
  const onReply = vi.fn();
  const onAskInSideChat = vi.fn();
  const onAddComment = vi.fn();
  render(
    <SelectionPopupActions
      position={{ x: 120, y: 80 }}
      onReply={onReply}
      onAskInSideChat={onAskInSideChat}
      onAddComment={onAddComment}
    />,
  );

  const reply = screen.getByRole("button", { name: "Reply" });
  expect(reply.parentElement).toHaveStyle({ position: "fixed", left: "120px", top: "80px" });
  fireEvent.click(reply);
  fireEvent.click(screen.getByRole("button", { name: "Ask in side chat" }));
  fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
  expect(onReply).toHaveBeenCalledTimes(1);
  expect(onAskInSideChat).toHaveBeenCalledTimes(1);
  expect(onAddComment).toHaveBeenCalledTimes(1);
});

it("offers only Reply without side chat or comment handlers", () => {
  render(<SelectionPopupActions position={{ x: 0, y: 0 }} onReply={() => undefined} />);
  expect(screen.queryByRole("button", { name: "Ask in side chat" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
});
