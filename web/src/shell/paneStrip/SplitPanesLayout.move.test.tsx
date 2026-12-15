// Dragging a split's pane by its strip row: a press past the threshold drags, the half it would
// take shows in the accent, a drop there moves it once however long the drag took, and every
// other ending moves nothing and gives the frames the pointer back.

import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { TerminalSplitState } from "@/lib/paneSplitLayout";
import type * as PaneDividerDragModule from "@/shell/paneDividerDrag";
import { createPaneDividerDrag } from "@/shell/paneDividerDrag";
import { SplitPanesLayout } from "@/shell/SplitPanesLayout";

import { resetAppPanes, setPendingAppPaneDrop } from "../appPanes";
import { PANE_STRIP_GRIP_ATTRIBUTE } from "./paneStripGrip";
import { PANE_DRAG_THRESHOLD_PX, type PaneDragOutside } from "./usePaneMoveDrag";

const SPLIT: TerminalSplitState = {
  layout: { axis: "columns", ratio: 0.5, children: ["a", "b"] },
  focusedKey: "a",
};

// The view is 800 × 600 px from the window's origin: a is x 0–400, b is x 400–800.
const VIEW = { left: 0, top: 0, right: 800, bottom: 600, width: 800, height: 600 };

const dividerDrag = createPaneDividerDrag();
vi.mock("@/shell/paneDividerDrag", async (importOriginal) => {
  const actual = await importOriginal<typeof PaneDividerDragModule>();
  return {
    ...actual,
    get paneDividerDrag() {
      return dividerDrag;
    },
  };
});

// The floating design splits a row into its title, the grip, and the rest, with either Pane
// corners; without it, the whole row does both.
const floating = vi.hoisted(() => ({ on: false, corners: true }));
vi.mock("../useFloatingPanes", () => ({
  useFloatingPanes: () => floating.on && floating.corners,
  useFloatingLayout: () => floating.on,
}));

function setup({
  single = false,
  zoomedKey = null as string | null,
  movable = true,
  outside = undefined as PaneDragOutside | undefined,
  toggleZoom = undefined as (() => void) | undefined,
  tabDropTarget = true,
  tabDropPreview = true,
} = {}) {
  const onMovePane = vi.fn();
  const refocusPane = vi.fn();
  const focus = { a: vi.fn(), b: vi.fn() };
  const panesRef = { current: null as HTMLDivElement | null };
  const view = (next: { split?: TerminalSplitState; zoomedKey?: string | null }) => (
    <TooltipProvider>
      <SplitPanesLayout
        conversationId="c1"
        split={next.split}
        singlePaneKey="a"
        paneIdOf={(key) => key}
        renderPane={(key) => <div data-testid={`content-${key}`} />}
        onResize={() => {}}
        panesRef={panesRef}
        zoomedKey={next.zoomedKey ?? null}
        onUnzoom={() => {}}
        sizing={() => null}
        strip={{
          paneOf: (key) => ({
            name: `shell ${key}`,
            commands: toggleZoom ? { toggleZoom } : null,
            focus: focus[key as "a" | "b"],
          }),
        }}
        onMovePane={movable ? onMovePane : undefined}
        refocusPane={refocusPane}
        paneDragOutside={outside}
        tabDropTarget={tabDropTarget}
        tabDropPreview={tabDropPreview}
      />
    </TooltipProvider>
  );
  const rendered = render(view({ split: single ? undefined : SPLIT, zoomedKey }));
  return {
    onMovePane,
    refocusPane,
    focus,
    rerender: (next: { split?: TerminalSplitState; zoomedKey?: string | null }) =>
      rendered.rerender(view(next)),
  };
}

const row = (key: string) => document.querySelector<HTMLElement>(`[data-pane-strip="${key}"]`)!;
const dropShown = () => document.querySelector("[data-pane-drop]")?.getAttribute("data-pane-drop");

const press = (key: string, x: number, y = 10) =>
  fireEvent.pointerDown(row(key), { button: 0, pointerId: 1, clientX: x, clientY: y });
/** A row's title, the grip a movable pane is dragged by. */
const grip = (key: string) => row(key).querySelector<HTMLElement>(`[${PANE_STRIP_GRIP_ATTRIBUTE}]`);
const pressGrip = (key: string, x: number, y = 10) =>
  fireEvent.pointerDown(grip(key)!, { button: 0, pointerId: 1, clientX: x, clientY: y });
const moveTo = (x: number, y: number) =>
  act(() => void fireEvent.pointerMove(window, { pointerId: 1, clientX: x, clientY: y }));
const release = (x: number, y: number) =>
  act(() => void fireEvent.pointerUp(window, { pointerId: 1, clientX: x, clientY: y }));

beforeEach(() => {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    // The window's controls take no room in the corner row, so each row shows its title.
    const width = this.hasAttribute("data-pane-strip-window-inset") ? 0 : VIEW.width;
    return { ...VIEW, width, right: width, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
  });
});

afterEach(() => {
  floating.on = false;
  floating.corners = true;
  resetAppPanes();
  cleanup();
  // A title bar a failed case left would shift every later case's rows.
  for (const strip of document.querySelectorAll(".electron-drag-strip")) strip.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("SplitPanesLayout: dragging a pane by its row", () => {
  it("makes a split's titles their drag grips, and not a lone or maximized pane's, nor without a mover", () => {
    setup();
    for (const key of ["a", "b"]) {
      expect(row(key).hasAttribute("data-pane-strip-movable")).toBe(true);
      // The grip holds the pane's name, which screen readers still read as the title.
      expect(grip(key)).not.toBeNull();
      expect(grip(key)!.querySelector("[data-testid=pane-strip-name]")).toHaveTextContent(
        `shell ${key}`,
      );
    }
    // No centred placeholder over the row's content: the title itself shows as the grip, as a
    // pill with the move icon, while the pointer is over it.
    expect(row("a").querySelector("[data-pane-strip-drag-handle]")).toBeNull();
    expect(grip("a")!.className).toMatch(/hover:bg-muted/);
    const moveIcon = grip("a")!.querySelector("[data-pane-strip-grip-icon]")!;
    expect(moveIcon).toHaveAttribute("aria-hidden");
    expect(moveIcon.className).toMatch(/(^|\s)hidden(\s|$)/);
    expect(moveIcon.className).toMatch(/group-hover\/pane-grip:flex/);
    // The row points as any row; the grab cursor shows only over the grip.
    expect(row("a").className).not.toMatch(/(^|\s)cursor-grab(\s|$)/);
    expect(row("a").className).toMatch(/data-\[pane-strip-over-grip\]:cursor-grab/);
    // A lone pane, a maximized one, and a shell that can't move panes: the row as it was.
    for (const options of [{ single: true }, { zoomedKey: "a" }, { movable: false }]) {
      cleanup();
      setup(options);
      expect(row("a").hasAttribute("data-pane-strip-movable")).toBe(false);
      expect(grip("a")).toBeNull();
      expect(row("a").querySelector("[data-pane-strip-grip-icon]")).toBeNull();
      // Nor does a press lift it.
      press("a", 200);
      expect(row("a").hasAttribute("data-pane-strip-held")).toBe(false);
      release(200, 10);
    }
  });

  it("lifts the pane from the press, before it drags, until the drag ends", () => {
    const now = vi.spyOn(performance, "now").mockReturnValue(1000);
    const { onMovePane } = setup();
    const card = (key: string) => row(key).parentElement!;
    const moveIconShownWhileHeld = () =>
      grip("a")!
        .querySelector("[data-pane-strip-grip-icon]")!
        .className.includes("group-data-[pane-strip-held]/pane-strip:flex");
    const lifted = (key: string) =>
      card(key).hasAttribute("data-pane-held") && row(key).hasAttribute("data-pane-strip-held");
    expect(lifted("a")).toBe(false);
    expect(card("a").className).not.toMatch(/shadow-lg|ring-primary/);

    // Pressed and not yet moved: lifted, its grip showing the move icon in the accent.
    press("a", 200);
    expect(lifted("a")).toBe(true);
    expect(lifted("b")).toBe(false);
    expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(false);
    expect(card("a").className).toMatch(/-translate-y-px/);
    expect(card("a").className).toMatch(/shadow-lg/);
    expect(card("a").className).toMatch(/ring-primary/);
    expect(card("a").parentElement!.className).toMatch(/z-\[5\]/);
    expect(moveIconShownWhileHeld()).toBe(true);
    expect(grip("a")!.className).toMatch(/group-data-\[pane-strip-held\]\/pane-strip:bg-muted/);

    // Still lifted through the drag, and set down where it lands.
    moveTo(780, 300);
    expect(lifted("a")).toBe(true);
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledTimes(1);
    expect(lifted("a")).toBe(false);

    // A plain click sets it down as it lets go.
    press("a", 200);
    expect(lifted("a")).toBe(true);
    release(200, 10);
    expect(lifted("a")).toBe(false);

    // Escape mid-drag, or a cancelled pointer, sets it down unmoved. Well after the click, so
    // the press isn't taken as a double-click's second.
    now.mockReturnValue(3000);
    press("a", 200);
    moveTo(780, 300);
    expect(lifted("a")).toBe(true);
    act(() => void fireEvent.keyDown(window, { key: "Escape" }));
    expect(lifted("a")).toBe(false);
    press("a", 200);
    act(() => void fireEvent.pointerCancel(window, { pointerId: 1 }));
    expect(lifted("a")).toBe(false);
    expect(onMovePane).toHaveBeenCalledTimes(1);
  });

  it("never lifts or drags on a Ctrl-press, the Mac's right-click, which opens the row's menu", () => {
    const { onMovePane } = setup();
    fireEvent.pointerDown(row("a"), { button: 0, ctrlKey: true, pointerId: 1, clientX: 200 });
    expect(row("a").hasAttribute("data-pane-strip-held")).toBe(false);
    moveTo(780, 300);
    expect(dropShown()).toBeUndefined();
    release(780, 300);
    expect(onMovePane).not.toHaveBeenCalled();
  });

  it("never drags from a double-click's second press, though it moves past the threshold", () => {
    const now = vi.spyOn(performance, "now").mockReturnValue(1000);
    const { onMovePane } = setup();
    press("a", 100);
    release(100, 10);
    now.mockReturnValue(1200);
    press("a", 101);
    moveTo(104, 13);
    expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(false);
    expect(dividerDrag.dragging()).toBe(false);
    moveTo(780, 300);
    expect(dropShown()).toBeUndefined();
    release(780, 300);
    expect(onMovePane).not.toHaveBeenCalled();
    // A press well after the click is a fresh one, and drags.
    now.mockReturnValue(3000);
    press("a", 100);
    moveTo(780, 300);
    expect(dropShown()).toBe("b:right");
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledTimes(1);
  });

  it("drags from a press on another pane's row right after a click on this one's, however near", () => {
    const now = vi.spyOn(performance, "now").mockReturnValue(1000);
    const { onMovePane } = setup();
    // A click just left of the divider, then a press just right of it, on b's row.
    press("a", 398);
    release(398, 10);
    now.mockReturnValue(1100);
    press("b", 402);
    moveTo(20, 300);
    expect(dropShown()).toBe("a:left");
    release(20, 300);
    expect(onMovePane).toHaveBeenCalledExactlyOnceWith({ key: "b", targetKey: "a", side: "left" });
  });

  it("starts a drag from a press on the title, its grip", () => {
    const { onMovePane } = setup();
    pressGrip("a", 200, 4);
    moveTo(780, 300);
    expect(dropShown()).toBe("b:right");
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledWith({ key: "a", targetKey: "b", side: "right" });
  });

  /** The Mac title bar's drag strip, `bottom` px tall; the view starts at `viewLeft`, `viewTop`. */
  function underTitleBar(bottom: number, viewTop: number, viewLeft = 0) {
    const strip = document.body.appendChild(document.createElement("div"));
    strip.className = "electron-drag-strip";
    vi.mocked(HTMLElement.prototype.getBoundingClientRect).mockImplementation(function (
      this: HTMLElement,
    ) {
      const top = this === strip ? 0 : viewTop;
      const left = this === strip ? 0 : viewLeft;
      const height = this === strip ? bottom : VIEW.height;
      return {
        ...VIEW,
        top,
        y: top,
        bottom: top + height,
        height,
        left,
        x: left,
        right: left + VIEW.width,
        toJSON: () => ({}),
      };
    });
    return strip;
  }

  it("marks no row as under the title bar where the window draws no drag strip", () => {
    setup();
    for (const key of ["a", "b"]) {
      expect(row(key).hasAttribute("data-pane-strip-window-top")).toBe(false);
    }
  });

  it("marks the rows of floating panes inset below the window's top, under its drag strip", () => {
    const strip = underTitleBar(48, 9);
    setup();
    for (const key of ["a", "b"]) {
      expect(row(key).hasAttribute("data-pane-strip-window-top")).toBe(true);
    }
    cleanup();
    strip.remove();
    // Panes that start where the drag strip ends sit below the title bar.
    const below = underTitleBar(48, 48);
    setup();
    expect(row("a").hasAttribute("data-pane-strip-window-top")).toBe(false);
    below.remove();
  });

  it("keeps the traffic-light room in the top-left row of floating panes inset from the corner", () => {
    const strip = underTitleBar(48, 9, 9);
    const { rerender } = setup();
    const inset = (key: string) => row(key).querySelector("[data-pane-strip-window-inset]");
    // The movable top-left row, a pane drag elsewhere, still leaves the window's controls room.
    expect(row("a").hasAttribute("data-pane-strip-movable")).toBe(true);
    expect(row("a").hasAttribute("data-pane-strip-window-top")).toBe(true);
    expect(inset("a")).not.toBeNull();
    expect(inset("b")).toBeNull();
    // A pane moved into the corner takes the room with it.
    rerender({
      split: { ...SPLIT, layout: { axis: "columns", ratio: 0.5, children: ["b", "a"] } },
    });
    expect(inset("b")).not.toBeNull();
    expect(inset("a")).toBeNull();
    cleanup();
    strip.remove();
    // A view starting right of the title bar's corner, beside an open sidebar, keeps none.
    const beside = underTitleBar(48, 9, 320);
    setup();
    expect(inset("a")).toBeNull();
    beside.remove();
  });

  it("keeps the rows along the window's top movable, and marks only those", () => {
    const strip = underTitleBar(48, 0);
    const { rerender } = setup();
    for (const key of ["a", "b"]) {
      expect(row(key).hasAttribute("data-pane-strip-window-top")).toBe(true);
      expect(row(key).hasAttribute("data-pane-strip-movable")).toBe(true);
    }
    // Stacked, the lower pane's row sits below the top edge.
    rerender({ split: { ...SPLIT, layout: { axis: "rows", ratio: 0.5, children: ["a", "b"] } } });
    expect(row("a").hasAttribute("data-pane-strip-window-top")).toBe(true);
    expect(row("b").hasAttribute("data-pane-strip-window-top")).toBe(false);
    expect(row("b").hasAttribute("data-pane-strip-movable")).toBe(true);
    strip.remove();
  });

  it("stays a click below the threshold: the pane gets the keyboard and nothing drags", () => {
    const { onMovePane, focus } = setup();
    press("a", 100);
    fireEvent.mouseDown(row("a"), { button: 0 });
    moveTo(100 + PANE_DRAG_THRESHOLD_PX - 1, 10);
    expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(false);
    expect(dividerDrag.dragging()).toBe(false);
    release(100 + PANE_DRAG_THRESHOLD_PX - 1, 10);
    expect(focus.a).toHaveBeenCalled();
    expect(onMovePane).not.toHaveBeenCalled();
  });

  it("previews the half of the pane it splits, and moves it there once on the drop", () => {
    vi.useFakeTimers();
    const { onMovePane, refocusPane } = setup();
    press("a", 100);
    moveTo(120, 10);
    expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(true);
    // Frames stop taking the pointer meanwhile, as for a divider drag.
    expect(dividerDrag.dragging()).toBe(true);
    // Over a itself: nowhere to drop.
    expect(dropShown()).toBeUndefined();
    // Near b's right edge: the preview covers b's right half, edged where it meets b, though a
    // ends up taking the whole right half once it leaves its place.
    moveTo(780, 300);
    expect(dropShown()).toBe("b:right");
    const drop = document.querySelector<HTMLElement>("[data-pane-drop]")!;
    expect(drop.style.left).toBe("75%");
    expect(drop.style.width).toBe("25%");
    expect(drop.className).toContain("border-l-2");
    expect(drop.className).toContain("bg-primary/15");
    // A slow drag still drops on release.
    act(() => void vi.advanceTimersByTime(2_000));
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledTimes(1);
    expect(onMovePane).toHaveBeenCalledWith({ key: "a", targetKey: "b", side: "right" });
    expect(dropShown()).toBeUndefined();
    expect(dividerDrag.dragging()).toBe(false);
    expect(refocusPane).not.toHaveBeenCalled();
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledTimes(1);
  });

  it("moves nothing on a drop over the pane itself or outside the panes", () => {
    const { onMovePane, refocusPane } = setup();
    press("a", 100);
    moveTo(200, 300);
    release(200, 300);
    press("a", 100);
    moveTo(900, 300);
    expect(dropShown()).toBeUndefined();
    release(900, 300);
    expect(onMovePane).not.toHaveBeenCalled();
    expect(refocusPane).toHaveBeenCalledTimes(2);
    expect(dividerDrag.dragging()).toBe(false);
  });

  it("ignores a press on the row's controls", () => {
    setup();
    const button = document.createElement("button");
    row("a").append(button);
    fireEvent.pointerDown(button, { button: 0, pointerId: 1, clientX: 100, clientY: 10 });
    moveTo(700, 300);
    expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(false);
    expect(dividerDrag.dragging()).toBe(false);
  });

  /** The window goes inactive, or, with `focused`, blurs as a frame takes the keyboard. */
  const blurWindow = async ({ focused = false } = {}) => {
    vi.spyOn(document, "hasFocus").mockReturnValue(focused);
    await act(async () => {
      window.dispatchEvent(new Event("blur"));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
  };

  const endings: [string, () => void | Promise<void>][] = [
    ["Escape", () => act(() => void fireEvent.keyDown(window, { key: "Escape" }))],
    [
      "a cancelled pointer",
      () => act(() => void fireEvent.pointerCancel(window, { pointerId: 1 })),
    ],
    [
      "a lost pointer",
      () => act(() => void fireEvent(row("a"), withPointerId(new Event("lostpointercapture")))),
    ],
    [
      "a hidden page",
      () => {
        vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
        act(() => void document.dispatchEvent(new Event("visibilitychange")));
      },
    ],
    ["an inactive window", () => blurWindow()],
  ];

  it.each(endings)(
    "ends on %s, moving nothing and giving the pane back its keyboard",
    async (_name, endIt) => {
      const { onMovePane, refocusPane } = setup();
      press("a", 100);
      moveTo(780, 300);
      expect(dropShown()).toBe("b:right");
      await endIt();
      expect(row("a").hasAttribute("data-pane-strip-held")).toBe(false);
      expect(dropShown()).toBeUndefined();
      expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(false);
      expect(dividerDrag.dragging()).toBe(false);
      expect(refocusPane).toHaveBeenCalledWith("a");
      release(780, 300);
      expect(onMovePane).not.toHaveBeenCalled();
    },
  );

  it.each(endings)(
    "sets a held pane down on %s before it drags, and it won't drag after",
    async (_name, endIt) => {
      const { onMovePane } = setup();
      press("a", 100);
      expect(row("a").hasAttribute("data-pane-strip-held")).toBe(true);
      await endIt();
      expect(row("a").hasAttribute("data-pane-strip-held")).toBe(false);
      expect(row("a").parentElement!.hasAttribute("data-pane-held")).toBe(false);
      moveTo(780, 300);
      expect(row("a").hasAttribute("data-pane-strip-dragging")).toBe(false);
      expect(dividerDrag.dragging()).toBe(false);
      expect(dropShown()).toBeUndefined();
      release(780, 300);
      expect(onMovePane).not.toHaveBeenCalled();
    },
  );

  it("lets Escape before a drag through to the pane, and keeps a drag's Escape to itself", () => {
    setup();
    const reached = vi.fn();
    document.addEventListener("keydown", reached);
    try {
      press("a", 100);
      act(() => void fireEvent.keyDown(document.body, { key: "Escape" }));
      expect(reached).toHaveBeenCalledTimes(1);
      press("a", 100);
      moveTo(780, 300);
      act(() => void fireEvent.keyDown(document.body, { key: "Escape" }));
      expect(reached).toHaveBeenCalledTimes(1);
    } finally {
      document.removeEventListener("keydown", reached);
      release(780, 300);
    }
  });

  it("stays held when a frame takes the keyboard from the press, and still drags", async () => {
    const { onMovePane } = setup();
    press("a", 100);
    await blurWindow({ focused: true });
    expect(row("a").hasAttribute("data-pane-strip-held")).toBe(true);
    moveTo(780, 300);
    expect(dropShown()).toBe("b:right");
    await blurWindow({ focused: true });
    expect(dropShown()).toBe("b:right");
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["another pane is maximized", { split: SPLIT, zoomedKey: "b" }],
    ["the split goes", { split: undefined }],
    [
      "the dragged pane goes",
      {
        split: {
          layout: { axis: "columns", ratio: 0.5, children: ["c", "b"] },
          focusedKey: "b",
        } satisfies TerminalSplitState,
      },
    ],
  ])("ends when %s, giving no pane the keyboard back", (_case, next) => {
    const { onMovePane, refocusPane, rerender } = setup();
    press("a", 100);
    moveTo(780, 300);
    rerender(next);
    expect(dividerDrag.dragging()).toBe(false);
    release(780, 300);
    expect(onMovePane).not.toHaveBeenCalled();
    expect(refocusPane).not.toHaveBeenCalled();
  });

  it("ends as the view unmounts, giving the frames the pointer back and no pane the keyboard", () => {
    const { refocusPane } = setup();
    press("a", 100);
    moveTo(780, 300);
    expect(dividerDrag.dragging()).toBe(true);
    cleanup();
    expect(dividerDrag.dragging()).toBe(false);
    expect(refocusPane).not.toHaveBeenCalled();
  });
});

function withPointerId(event: Event): Event {
  Object.defineProperty(event, "pointerId", { value: 1 });
  return event;
}

describe("SplitPanesLayout: off the split", () => {
  it("follows a pane dragged off every spot, and lets the place it's dropped on take it", () => {
    const outside = { over: vi.fn(), drop: vi.fn(() => true) };
    const { onMovePane, refocusPane } = setup({ outside });
    press("a", 100);
    moveTo(120, 10);
    // Over its own pane: no spot, so the place off the split hears where it is.
    expect(outside.over).toHaveBeenLastCalledWith("a", { x: 120, y: 10 });
    moveTo(780, 300);
    expect(outside.over).toHaveBeenLastCalledWith("a", null);
    moveTo(900, 300);
    release(900, 300);
    expect(outside.drop).toHaveBeenCalledWith("a", { x: 900, y: 300 });
    expect(outside.over).toHaveBeenLastCalledWith("a", null);
    expect(onMovePane).not.toHaveBeenCalled();
    expect(refocusPane).not.toHaveBeenCalled();
    expect(dividerDrag.dragging()).toBe(false);
  });

  it("gives the pane the keyboard back when the place off the split refuses it", () => {
    const outside = { over: vi.fn(), drop: vi.fn(() => false) };
    const { refocusPane } = setup({ outside });
    press("a", 100);
    moveTo(900, 300);
    release(900, 300);
    expect(refocusPane).toHaveBeenCalledWith("a");
  });

  it("ends the drag as the split changes under it, though the pointer stays put, landing nothing", () => {
    const columnOverRows = (ratio: number): TerminalSplitState => ({
      layout: {
        axis: "columns",
        ratio: 0.5,
        children: ["a", { axis: "rows", ratio, children: ["b", "c"] }],
      },
      focusedKey: "a",
    });
    const { onMovePane, refocusPane, rerender } = setup();
    rerender({ split: columnOverRows(0.5) });
    press("a", 100);
    moveTo(120, 10);
    // b is the right column's top half: its right side is the right quarter of that half.
    moveTo(780, 100);
    const preview = () => document.querySelector<HTMLElement>("[data-pane-drop]");
    expect(dropShown()).toBe("b:right");
    expect(preview()!.style.height).toBe("50%");
    // The saved split changes to 70/30 with no pointer move: the drag ends, as on Escape.
    rerender({ split: columnOverRows(0.7) });
    expect(preview()).toBeNull();
    expect(row("a").hasAttribute("data-pane-strip-held")).toBe(false);
    expect(refocusPane).toHaveBeenCalledWith("a");
    release(780, 100);
    expect(onMovePane).not.toHaveBeenCalled();
  });

  it("keeps a held press, not yet a drag, through a change to the split", () => {
    const { onMovePane, rerender } = setup();
    press("a", 100);
    rerender({
      split: { ...SPLIT, layout: { axis: "columns", ratio: 0.6, children: ["a", "b"] } },
    });
    expect(row("a").hasAttribute("data-pane-strip-held")).toBe(true);
    moveTo(120, 10);
    moveTo(780, 300);
    release(780, 300);
    expect(onMovePane).toHaveBeenCalledOnce();
  });

  it("offers Bottom below a tall pane's middle, and keeps it near the diagonal as it lands", () => {
    const { onMovePane } = setup();
    press("a", 100);
    moveTo(120, 10);
    // b is 400 wide and 600 tall: two thirds of the way down its middle is its bottom zone.
    moveTo(600, 400);
    expect(dropShown()).toBe("b:bottom");
    // Just past the diagonal toward the right, Bottom stays: the right isn't clearly nearer.
    moveTo(680, 408);
    expect(dropShown()).toBe("b:bottom");
    release(680, 408);
    expect(onMovePane).toHaveBeenCalledWith({ key: "a", targetKey: "b", side: "bottom" });
  });

  it("shows where a sidebar tab dragged over the panes would open", () => {
    setup();
    expect(dropShown()).toBeUndefined();
    act(() =>
      setPendingAppPaneDrop("c1", {
        targetKey: "b",
        side: "bottom",
        area: { left: 50, top: 50, width: 50, height: 50 },
      }),
    );
    expect(dropShown()).toBe("b:bottom");
    act(() => setPendingAppPaneDrop("c1", null));
    expect(dropShown()).toBeUndefined();
  });
  it("stays the drop's target while hidden, leaving its preview to the chat shown over it", () => {
    setup({ tabDropPreview: false });
    expect(document.querySelector('[data-split-panes="c1"]')).not.toBeNull();
    act(() =>
      setPendingAppPaneDrop("c1", {
        targetKey: "b",
        side: "bottom",
        area: { left: 50, top: 50, width: 50, height: 50 },
      }),
    );
    expect(dropShown()).toBeUndefined();
  });

  it("leaves a sidebar tab's drop to the main split, showing none in the sidebar's panes", () => {
    setup({ tabDropTarget: false });
    expect(document.querySelector("[data-split-panes]")).toBeNull();
    act(() =>
      setPendingAppPaneDrop("c1", {
        targetKey: "b",
        side: "bottom",
        area: { left: 50, top: 50, width: 50, height: 50 },
      }),
    );
    expect(dropShown()).toBeUndefined();
  });
});

describe("SplitPanesLayout: a floating pane's title grip", () => {
  const held = (key: string) => row(key).hasAttribute("data-pane-strip-held");

  beforeEach(() => {
    floating.on = true;
  });

  it("lifts and drags the pane from a press on its title", () => {
    const { onMovePane } = setup();
    pressGrip("a", 20);
    expect(held("a")).toBe(true);
    moveTo(20 + PANE_DRAG_THRESHOLD_PX + 1, 10);
    moveTo(700, 300);
    release(700, 300);
    expect(onMovePane).toHaveBeenCalledOnce();
  });

  it.each([
    ["floating panes", true],
    ["sharp corners", false],
  ])(
    "with %s, only focuses the pane from a press beside its title, never lifting or dragging it",
    (_, corners) => {
      floating.corners = corners;
      const { onMovePane, focus } = setup();
      press("a", 300);
      fireEvent.mouseDown(row("a"), { button: 0, clientX: 300, clientY: 10 });
      expect(held("a")).toBe(false);
      moveTo(700, 300);
      release(700, 300);
      expect(onMovePane).not.toHaveBeenCalled();
      expect(dropShown()).toBeUndefined();
      expect(focus.a).toHaveBeenCalled();
    },
  );

  it("maximizes on a double-click beside the title, and not on it", () => {
    const toggleZoom = vi.fn();
    setup({ toggleZoom });
    fireEvent.doubleClick(grip("a")!, { button: 0, clientX: 20, clientY: 10 });
    expect(toggleZoom).not.toHaveBeenCalled();
    fireEvent.doubleClick(row("a"), { button: 0, clientX: 300, clientY: 10 });
    expect(toggleZoom).toHaveBeenCalledOnce();
  });

  it("keeps a compact row's icon as its grip, the name left for screen readers", () => {
    // Too narrow for its title: the strip folds to its controls.
    vi.mocked(HTMLElement.prototype.getBoundingClientRect).mockImplementation(function (
      this: HTMLElement,
    ) {
      const width = this.hasAttribute("data-pane-strip-window-inset") ? 0 : 100;
      return { ...VIEW, width, right: width, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    });
    const toggleZoom = vi.fn();
    setup({ toggleZoom });
    expect(row("a").hasAttribute("data-pane-strip-compact")).toBe(true);
    // The icon still shows, as the grip; the name stays for screen readers only.
    expect(grip("a")).not.toBeNull();
    const icon = grip("a")!.querySelector("[aria-hidden]:not([data-pane-strip-grip-icon])")!;
    expect(icon.className).not.toMatch(/(^|\s)hidden(\s|$)/);
    expect(grip("a")!.querySelector("[data-testid=pane-strip-name]")!.className).toContain(
      "sr-only",
    );
    pressGrip("a", 8);
    expect(held("a")).toBe(true);
    release(8, 10);
    // Beside the grip a press only focuses, and a double-click maximizes.
    press("a", 60);
    expect(held("a")).toBe(false);
    release(60, 10);
    fireEvent.doubleClick(row("a"), { button: 0, clientX: 60, clientY: 10 });
    expect(toggleZoom).toHaveBeenCalledOnce();
  });

  it("shows the grab cursor over the title only", () => {
    setup();
    fireEvent.pointerMove(grip("a")!, { pointerId: 1, clientX: 20, clientY: 10 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(true);
    fireEvent.pointerMove(row("a"), { pointerId: 1, clientX: 300, clientY: 10 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(false);
    fireEvent.pointerMove(grip("a")!, { pointerId: 1, clientX: 20, clientY: 10 });
    fireEvent.pointerLeave(row("a"), { pointerId: 1 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(false);
  });

  it("keeps the grabbing cursor through a hold, though the row's pointer capture retargets moves to it", () => {
    setup();
    fireEvent.pointerMove(grip("a")!, { pointerId: 1, clientX: 20, clientY: 10 });
    pressGrip("a", 20);
    expect(held("a")).toBe(true);
    // Captured, the pointer's moves land on the row itself, wherever the pointer is.
    fireEvent.pointerMove(row("a"), { pointerId: 1, clientX: 24, clientY: 10 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(true);
    expect(row("a").className).toMatch(
      /data-\[pane-strip-held\]:data-\[pane-strip-over-grip\]:cursor-grabbing/,
    );
    moveTo(700, 300);
    fireEvent.pointerMove(row("a"), { pointerId: 1, clientX: 700, clientY: 300 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(true);
    release(700, 300);
    // Set down, the next move reads where the pointer is again.
    fireEvent.pointerMove(row("a"), { pointerId: 1, clientX: 300, clientY: 10 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(false);
  });

  it("drops the icon grip from a compact row with no room for it, moving from anywhere instead", () => {
    // Narrower than the icon beside the row's padding: only the controls fit.
    vi.mocked(HTMLElement.prototype.getBoundingClientRect).mockImplementation(function (
      this: HTMLElement,
    ) {
      const width = this.hasAttribute("data-pane-strip-window-inset") ? 0 : 40;
      return { ...VIEW, width, right: width, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    });
    setup();
    expect(row("a").hasAttribute("data-pane-strip-compact")).toBe(true);
    expect(grip("a")).toBeNull();
    // A press on the row's blank space lifts the pane, so it can still be dragged.
    press("a", 10);
    expect(held("a")).toBe(true);
    release(10, 10);
    expect(held("a")).toBe(false);
  });

  it("keeps the whole row for moving and maximizing without floating panes, its title the grip shown", () => {
    floating.on = false;
    const toggleZoom = vi.fn();
    const { onMovePane } = setup({ toggleZoom });
    // The title still shows as the grip, under the grab cursor.
    fireEvent.pointerMove(grip("a")!, { pointerId: 1, clientX: 20, clientY: 10 });
    expect(row("a").hasAttribute("data-pane-strip-over-grip")).toBe(true);
    // Without floating panes a press beside the title also lifts and drags the pane.
    press("a", 300);
    expect(held("a")).toBe(true);
    moveTo(300 + PANE_DRAG_THRESHOLD_PX + 1, 10);
    moveTo(700, 300);
    release(700, 300);
    expect(onMovePane).toHaveBeenCalledOnce();
    // And a double-click on the title still maximizes.
    fireEvent.doubleClick(grip("a")!, { button: 0, clientX: 20, clientY: 10 });
    expect(toggleZoom).toHaveBeenCalledOnce();
  });
});
