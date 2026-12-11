import { StrictMode, useLayoutEffect, useRef, useState } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ResponsiveViewerSlot } from "./ResponsiveViewerSlot";

afterEach(cleanup);

it("preserves the editor, draft, focus, and backward selection across layout changes", () => {
  function Draft() {
    const [draft, setDraft] = useState("");
    return (
      <>
        <textarea
          aria-label="Comment draft"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
        />
        <div contentEditable suppressContentEditableWarning role="textbox">
          Code sample
        </div>
      </>
    );
  }
  const mobileTarget = document.createElement("div");
  document.body.appendChild(mobileTarget);
  const slot = (mobile: boolean) => (
    <StrictMode>
      <ResponsiveViewerSlot mobile={mobile} mobileTarget={mobileTarget}>
        <Draft />
      </ResponsiveViewerSlot>
    </StrictMode>
  );
  const { rerender, unmount } = render(slot(false));
  const draft = screen.getByLabelText("Comment draft");
  fireEvent.change(draft, { target: { value: "Unsaved comment" } });
  const editor = screen.getByRole("textbox", { name: "" });
  editor.focus();
  const text = editor.firstChild!;
  document.getSelection()!.setBaseAndExtent(text, 6, text, 1);

  for (const mobile of [true, false, true]) {
    rerender(slot(mobile));
    expect(screen.getByLabelText("Comment draft")).toBe(draft);
    expect(draft).toHaveValue("Unsaved comment");
    expect(screen.getByRole("textbox", { name: "" })).toBe(editor);
    expect(mobileTarget.contains(editor)).toBe(mobile);
    expect(editor).toHaveFocus();
    expect(document.getSelection()!.anchorOffset).toBe(6);
    expect(document.getSelection()!.focusOffset).toBe(1);
  }
  unmount();
  expect(mobileTarget).toBeEmptyDOMElement();
  mobileTarget.remove();
});

it.each([false, true])(
  "keeps its content in the page until the content's own cleanup has run (mobile: %s)",
  (mobile) => {
    const mobileTarget = document.body.appendChild(document.createElement("div"));
    const connectedAtCleanup: boolean[] = [];
    function Leaving() {
      const ref = useRef<HTMLSpanElement>(null);
      useLayoutEffect(() => {
        const element = ref.current;
        return () => void connectedAtCleanup.push(element?.isConnected ?? false);
      }, []);
      return <span ref={ref} />;
    }
    const { unmount } = render(
      <ResponsiveViewerSlot mobile={mobile} mobileTarget={mobileTarget}>
        <Leaving />
      </ResponsiveViewerSlot>,
    );

    unmount();

    // A space's frame moves to the frame cache from there; off the page it would be lost.
    expect(connectedAtCleanup).toEqual([true]);
    expect(mobileTarget).toBeEmptyDOMElement();
    mobileTarget.remove();
  },
);

it("attaches an initially mobile viewer when its target becomes available", () => {
  const { rerender } = render(
    <ResponsiveViewerSlot mobile mobileTarget={null}>
      Viewer
    </ResponsiveViewerSlot>,
  );
  expect(screen.getByText("Viewer")).toBeInTheDocument();
  const mobileTarget = document.createElement("div");
  document.body.appendChild(mobileTarget);
  rerender(
    <ResponsiveViewerSlot mobile mobileTarget={mobileTarget}>
      Viewer
    </ResponsiveViewerSlot>,
  );
  expect(mobileTarget).toHaveTextContent("Viewer");
  cleanup();
  expect(mobileTarget).toBeEmptyDOMElement();
  mobileTarget.remove();
});

it.each(["hidden", "blurred", "elsewhere"] as const)(
  "restores only implicitly lost focus when the draft was %s before moving",
  (reason) => {
    const mobileTarget = document.createElement("div");
    document.body.appendChild(mobileTarget);
    const slot = (mobile: boolean) => (
      <>
        <button type="button">Outside viewer</button>
        <ResponsiveViewerSlot mobile={mobile} mobileTarget={mobileTarget}>
          <textarea aria-label="Comment draft" defaultValue="Unsaved comment" />
        </ResponsiveViewerSlot>
      </>
    );
    const { rerender, unmount } = render(slot(false));
    const draft = screen.getByLabelText<HTMLTextAreaElement>("Comment draft");
    draft.focus();
    draft.setSelectionRange(2, 7, "backward");
    // jsdom has no layout; model whether the old slot still has a CSS box.
    vi.spyOn(draft, "getClientRects").mockReturnValue(
      (reason === "blurred" ? [new DOMRect()] : []) as unknown as DOMRectList,
    );
    draft.blur();
    if (reason === "elsewhere") {
      const outside = screen.getByRole("button", { name: "Outside viewer" });
      outside.focus();
      outside.blur();
    }
    expect(document.body).toHaveFocus();
    rerender(slot(true));
    expect(mobileTarget).toContainElement(draft);
    expect(draft).toHaveValue("Unsaved comment");
    if (reason === "hidden") {
      expect(draft).toHaveFocus();
      expect([draft.selectionStart, draft.selectionEnd, draft.selectionDirection]).toEqual([
        2,
        7,
        "backward",
      ]);
    } else {
      expect(document.body).toHaveFocus();
    }
    unmount();
    mobileTarget.remove();
  },
);

it("gives the host and its desktop place no box in the contents layout", () => {
  const mobileTarget = document.createElement("div");
  document.body.appendChild(mobileTarget);
  const slot = (mobile: boolean) => (
    <div data-testid="row">
      <ResponsiveViewerSlot mobile={mobile} mobileTarget={mobileTarget} layout="contents">
        <aside>Sidebar</aside>
      </ResponsiveViewerSlot>
    </div>
  );
  const { rerender } = render(slot(false));
  const sidebar = screen.getByText("Sidebar");
  const host = sidebar.parentElement!;
  expect(host).toHaveClass("contents");
  expect(host.parentElement).toHaveClass("contents");
  expect(host.parentElement!.parentElement).toBe(screen.getByTestId("row"));

  rerender(slot(true));
  expect(screen.getByText("Sidebar")).toBe(sidebar);
  expect(host.parentElement).toBe(mobileTarget);
  cleanup();
  mobileTarget.remove();
});

it.each([true, false])(
  "puts what was scrolled back after a layout change only when it keeps scroll (%s)",
  (keepsScroll) => {
    const mobileTarget = document.createElement("div");
    document.body.appendChild(mobileTarget);
    const slot = (mobile: boolean) => (
      <ResponsiveViewerSlot mobile={mobile} mobileTarget={mobileTarget} keepsScroll={keepsScroll}>
        <div data-testid="scroller">Long review</div>
      </ResponsiveViewerSlot>
    );
    const { rerender, unmount } = render(slot(false));
    const scroller = screen.getByTestId("scroller");
    // jsdom has no layout; model a browser, where a move clears the moved node's scroll.
    const offset = { top: 0, left: 0 };
    Object.defineProperty(scroller, "scrollTop", {
      get: () => offset.top,
      set: (value: number) => (offset.top = value),
    });
    Object.defineProperty(scroller, "scrollLeft", {
      get: () => offset.left,
      set: (value: number) => (offset.left = value),
    });
    const appendChild = Node.prototype.appendChild;
    const moves = vi.spyOn(Node.prototype, "appendChild").mockImplementation(function <
      T extends Node,
    >(this: Node, node: T) {
      if (node.contains(scroller)) Object.assign(offset, { top: 0, left: 0 });
      return appendChild.call(this, node) as T;
    });
    try {
      Object.assign(offset, { top: 2400, left: 30 });
      fireEvent.scroll(scroller);

      for (const mobile of [true, false]) {
        rerender(slot(mobile));
        expect(mobileTarget.contains(scroller)).toBe(mobile);
        expect(offset).toEqual(keepsScroll ? { top: 2400, left: 30 } : { top: 0, left: 0 });
      }
    } finally {
      moves.mockRestore();
      unmount();
      mobileTarget.remove();
    }
  },
);

it("releases a scrolled element removed without a layout change", async () => {
  const mobileTarget = document.createElement("div");
  document.body.appendChild(mobileTarget);
  const slot = (mobile: boolean) => (
    <ResponsiveViewerSlot mobile={mobile} mobileTarget={mobileTarget} keepsScroll>
      <div data-testid="tabs" />
    </ResponsiveViewerSlot>
  );
  const { rerender, unmount } = render(slot(false));
  const tabs = screen.getByTestId("tabs");
  const closedTab = document.createElement("div");
  let top = 0;
  Object.defineProperty(closedTab, "scrollTop", {
    get: () => top,
    set: (value: number) => (top = value),
  });
  tabs.appendChild(closedTab);
  try {
    top = 2400;
    fireEvent.scroll(closedTab);
    // The tab closes at the same width; let the removal be observed.
    closedTab.remove();
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });

    // Had the slot kept it, a later move would give it the closed tab's old place.
    top = 0;
    tabs.appendChild(closedTab);
    rerender(slot(true));
    expect(mobileTarget.contains(closedTab)).toBe(true);
    expect(top).toBe(0);
  } finally {
    unmount();
    mobileTarget.remove();
  }
});
