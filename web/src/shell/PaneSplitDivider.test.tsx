import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { paneDividerDrag } from "@/shell/paneDividerDrag";
import { PaneSplitDivider } from "@/shell/PaneSplitDivider";

describe("PaneSplitDivider drags", () => {
  // Each test's spies, such as the body's mocked bounds, end with it.
  afterEach(() => vi.restoreAllMocks());
  const divider = {
    axis: "columns" as const,
    area: { left: 0, top: 0, width: 100, height: 100 },
    ratio: 0.5,
    path: [],
  };

  function renderDivider() {
    const onCommit = vi.fn();
    const onAbort = vi.fn();
    const view = render(
      <PaneSplitDivider
        divider={divider}
        containerRef={{ current: document.body }}
        onResize={vi.fn()}
        onCommit={onCommit}
        onAbort={onAbort}
      />,
    );
    const element = screen.getByRole("separator");
    element.setPointerCapture = vi.fn();
    element.hasPointerCapture = () => true;
    element.releasePointerCapture = vi.fn();
    const rerender = (dragging: boolean) =>
      view.rerender(
        <PaneSplitDivider
          divider={divider}
          containerRef={{ current: document.body }}
          onResize={vi.fn()}
          onCommit={onCommit}
          onAbort={onAbort}
          dragging={dragging}
        />,
      );
    return { ...view, rerender, element, onCommit, onAbort };
  }

  it.each([
    ["pointerUp", "saves"],
    ["pointerCancel", "drops"],
  ] as const)("is a window drag from pointer down until %s, which %s its sizes", (end, outcome) => {
    const { element, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1 });
    expect(paneDividerDrag.dragging()).toBe(true);
    fireEvent[end](element, { pointerId: 1 });
    expect(paneDividerDrag.dragging()).toBe(false);
    expect(onCommit).toHaveBeenCalledTimes(outcome === "saves" ? 1 : 0);
    expect(onAbort).toHaveBeenCalledTimes(outcome === "drops" ? 1 : 0);
  });

  it("saves once on a release, though the pointer's capture ends right after", () => {
    const { element, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1 });
    fireEvent.pointerUp(element, { pointerId: 1 });
    fireEvent.lostPointerCapture(element, { pointerId: 1 });
    expect(onCommit).toHaveBeenCalledOnce();
    expect(onAbort).not.toHaveBeenCalled();
  });

  // The window can lose focus either side of the handle losing its capture.
  it.each([
    ["before its capture ends", ["blur", "lostPointerCapture"]],
    ["after its capture ends", ["lostPointerCapture", "blur"]],
    ["while it holds its capture", ["blur"]],
  ] as const)("drops its sizes once when the window blurs %s", (_case, steps) => {
    const { element, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1 });
    for (const step of steps) {
      if (step === "blur") fireEvent.blur(window);
      else fireEvent.lostPointerCapture(element, { pointerId: 1 });
    }
    fireEvent.pointerUp(document.body, { pointerId: 1 });
    fireEvent.pointerUp(element, { pointerId: 1 });
    fireEvent.blur(window);
    expect(onAbort).toHaveBeenCalledExactlyOnceWith("window-blur");
    expect(onCommit).not.toHaveBeenCalled();
    expect(paneDividerDrag.dragging()).toBe(false);
  });

  describe("after its capture ends before the release, as the macOS app can end it", () => {
    function pressAndLose() {
      const rendered = renderDivider();
      fireEvent.pointerDown(rendered.element, { pointerId: 1 });
      fireEvent.lostPointerCapture(rendered.element, { pointerId: 1 });
      return rendered;
    }

    it("follows the pointer and saves on its release, wherever it lands", () => {
      const { onCommit, onAbort, rerender } = pressAndLose();
      rerender(true);
      expect(paneDividerDrag.dragging()).toBe(true);
      expect(onAbort).not.toHaveBeenCalled();
      fireEvent.pointerUp(document.body, { pointerId: 1 });
      expect(onCommit).toHaveBeenCalledOnce();
      expect(onAbort).not.toHaveBeenCalled();
      expect(paneDividerDrag.dragging()).toBe(false);
      // The window stops following: a later release elsewhere saves nothing more.
      fireEvent.pointerUp(document.body, { pointerId: 1 });
      expect(onCommit).toHaveBeenCalledOnce();
    });

    it("keeps moving the divider with the pointer's moves, and ignores another pointer", () => {
      const onResize = vi.fn();
      render(
        <PaneSplitDivider
          divider={divider}
          containerRef={{ current: document.body }}
          onResize={onResize}
          onCommit={vi.fn()}
          onAbort={vi.fn()}
        />,
      );
      const element = screen.getAllByRole("separator").at(-1)!;
      element.setPointerCapture = vi.fn();
      element.hasPointerCapture = () => false;
      vi.spyOn(document.body, "getBoundingClientRect").mockReturnValue({
        left: 0,
        top: 0,
        width: 1000,
        height: 500,
      } as DOMRect);
      fireEvent.pointerDown(element, { pointerId: 1 });
      fireEvent.lostPointerCapture(element, { pointerId: 1 });
      fireEvent.pointerMove(document.body, { pointerId: 2, buttons: 1, clientX: 100 });
      expect(onResize).not.toHaveBeenCalled();
      fireEvent.pointerMove(document.body, { pointerId: 1, buttons: 1, clientX: 300 });
      expect(onResize).toHaveBeenCalledWith([], 0.3, false);
    });

    it("drops its sizes on a cancel", () => {
      const { onCommit, onAbort } = pressAndLose();
      fireEvent.pointerCancel(document.body, { pointerId: 1 });
      expect(onAbort).toHaveBeenCalledExactlyOnceWith("pointer-cancelled");
      expect(onCommit).not.toHaveBeenCalled();
      expect(paneDividerDrag.dragging()).toBe(false);
    });

    it("takes the button-up move that ended the capture as the release, as on a quick release", () => {
      // The macOS app's order: the capture ends with the button up, a button-up move reaches the
      // handle, and the release lands on the pane under the pointer 2 ms later.
      const { element, onCommit, onAbort } = renderDivider();
      fireEvent.pointerDown(element, { pointerId: 1, buttons: 1 });
      fireEvent.pointerMove(element, { pointerId: 1, buttons: 1 });
      fireEvent.lostPointerCapture(element, { pointerId: 1, buttons: 0 });
      fireEvent.pointerMove(element, { pointerId: 1, buttons: 0 });
      expect(onCommit).toHaveBeenCalledOnce();
      expect(onAbort).not.toHaveBeenCalled();
      expect(paneDividerDrag.dragging()).toBe(false);
      fireEvent.pointerUp(document.body, { pointerId: 1, buttons: 0 });
      expect(onCommit).toHaveBeenCalledOnce();
    });

    it("stops following once it goes", () => {
      const { onCommit, onAbort, unmount } = pressAndLose();
      unmount();
      fireEvent.pointerUp(document.body, { pointerId: 1 });
      expect(onCommit).not.toHaveBeenCalled();
      expect(onAbort).not.toHaveBeenCalled();
    });
  });

  it("follows its pointer through the document while the handle still holds it", () => {
    const onResize = vi.fn();
    render(
      <PaneSplitDivider
        divider={divider}
        containerRef={{ current: document.body }}
        onResize={onResize}
        onCommit={vi.fn()}
        onAbort={vi.fn()}
      />,
    );
    const element = screen.getAllByRole("separator").at(-1)!;
    element.setPointerCapture = vi.fn();
    vi.spyOn(document.body, "getBoundingClientRect").mockReturnValue({
      left: 0,
      top: 0,
      width: 1000,
      height: 500,
    } as DOMRect);
    fireEvent.pointerDown(element, { pointerId: 1 });
    // One move, though it reaches the handle and the document's listener on its way.
    fireEvent.pointerMove(element, { pointerId: 1, buttons: 1, clientX: 400 });
    expect(onResize).toHaveBeenCalledOnce();
    expect(onResize).toHaveBeenCalledWith([], 0.4, false);
  });

  it("drops its sizes on a move with the button up, though its capture never ended", () => {
    const { element, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1 });
    fireEvent.pointerMove(element, { pointerId: 1, buttons: 0 });
    expect(onAbort).toHaveBeenCalledExactlyOnceWith("button-up-move");
    expect(onCommit).not.toHaveBeenCalled();
  });

  it("drops its sizes on a move with the button up where the handle can't say it lost the capture", () => {
    const { element, onCommit, onAbort } = renderDivider();
    // No hasPointerCapture and no lostpointercapture: no sign the capture ended.
    Object.defineProperty(element, "hasPointerCapture", { value: undefined });
    fireEvent.pointerDown(element, { pointerId: 1 });
    fireEvent.pointerMove(element, { pointerId: 1, buttons: 0 });
    expect(onAbort).toHaveBeenCalledExactlyOnceWith("button-up-move");
    expect(onCommit).not.toHaveBeenCalled();
  });

  it("keeps its drag through another finger's press, lifting or cancelling", () => {
    const { element, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1, button: 0 });
    fireEvent.pointerDown(element, { pointerId: 2, button: 0 });
    expect(element.setPointerCapture).toHaveBeenCalledTimes(1);
    fireEvent.pointerUp(element, { pointerId: 2 });
    fireEvent.pointerCancel(element, { pointerId: 2 });
    expect(paneDividerDrag.dragging()).toBe(true);
    expect(onCommit).not.toHaveBeenCalled();
    expect(onAbort).not.toHaveBeenCalled();
    fireEvent.pointerUp(element, { pointerId: 1 });
    expect(onCommit).toHaveBeenCalledOnce();
    expect(paneDividerDrag.dragging()).toBe(false);
  });

  it.each([
    [1, "middle"],
    [2, "right"],
  ])("isn't a drag from button %i, the %s button", (button) => {
    const { element, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1, button });
    expect(paneDividerDrag.dragging()).toBe(false);
    expect(element.setPointerCapture).not.toHaveBeenCalled();
    fireEvent.pointerUp(element, { pointerId: 1, button });
    expect(onCommit).not.toHaveBeenCalled();
    expect(onAbort).not.toHaveBeenCalled();
  });

  it("lets the pointer go once the layout ends its drag", () => {
    const { element, rerender, onCommit, onAbort } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1 });
    rerender(true);
    expect(element.releasePointerCapture).not.toHaveBeenCalled();
    rerender(false);
    expect(element.releasePointerCapture).toHaveBeenCalledWith(1);
    expect(paneDividerDrag.dragging()).toBe(false);
    // Letting it go ends its capture, which ends nothing more.
    fireEvent.lostPointerCapture(element, { pointerId: 1 });
    expect(onCommit).not.toHaveBeenCalled();
    expect(onAbort).not.toHaveBeenCalled();
  });

  it("ends its drag when it goes mid-drag", () => {
    const { element, unmount } = renderDivider();
    fireEvent.pointerDown(element, { pointerId: 1 });
    unmount();
    expect(paneDividerDrag.dragging()).toBe(false);
  });

  it("isn't a drag from the keyboard", () => {
    const { element } = renderDivider();
    fireEvent.keyDown(element, { key: "ArrowRight" });
    expect(paneDividerDrag.dragging()).toBe(false);
  });
});

describe("PaneSplitDivider keys", () => {
  const render50 = (ratio: number, onResize = vi.fn()) => {
    render(
      <PaneSplitDivider
        divider={{
          axis: "columns",
          area: { left: 0, top: 0, width: 100, height: 100 },
          ratio,
          path: [],
        }}
        containerRef={{ current: document.body }}
        onResize={onResize}
        onCommit={vi.fn()}
      />,
    );
    return { onResize, element: screen.getByRole("separator") };
  };

  afterEach(cleanup);

  it("steps the divider along its axis, a final resize each time", () => {
    const { onResize, element } = render50(0.5);
    fireEvent.keyDown(element, { key: "ArrowRight" });
    expect(onResize).toHaveBeenLastCalledWith([], 0.53, true);
    fireEvent.keyDown(element, { key: "ArrowUp" });
    expect(onResize).toHaveBeenCalledTimes(1);
  });

  it("lets a proportional split past the limits step back in, never further out", () => {
    const { onResize, element } = render50(0.9);
    expect(element).toHaveAttribute("aria-valuemax", "90");
    fireEvent.keyDown(element, { key: "ArrowRight" });
    expect(onResize).not.toHaveBeenCalled();
    fireEvent.keyDown(element, { key: "ArrowLeft" });
    expect(onResize).toHaveBeenLastCalledWith([], 0.85, true);
  });
});
