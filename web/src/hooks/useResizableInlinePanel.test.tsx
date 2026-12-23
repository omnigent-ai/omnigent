import { useLayoutEffect } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { resetWidthStoreForTesting, useResizableInlinePanel } from "./useResizableInlinePanel";

// useResizableInlinePanel keeps its width in a module-level store shared across
// all callers, re-seeded per conversation. resetWidthStoreForTesting clears it
// between tests so cases are fully independent. A 2000px viewport gives a
// 1512px clamp ceiling (2000 - 480 chat minimum - 8 gap); the default width
// there is 600 (0.36 * 2000 = 720, clamped to the [420, 600] band).

const SESSION = "conv_test";
const originalInnerWidth = window.innerWidth;

function setInnerWidth(px: number): void {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: px });
}

// Simulate a manual resize via the public keyboard handle (ArrowLeft widens by
// 20px). Returns the resulting panelWidth.
function nudgeWiderOnce(result: { current: ReturnType<typeof useResizableInlinePanel> }): number {
  act(() =>
    result.current.handleProps.onKeyDown({
      key: "ArrowLeft",
      preventDefault: () => {},
    } as React.KeyboardEvent),
  );
  return result.current.panelWidth;
}

beforeEach(() => {
  setInnerWidth(2000);
});

afterEach(() => {
  localStorage.clear();
  resetWidthStoreForTesting();
  setInnerWidth(originalInnerWidth);
});

describe("useResizableInlinePanel persistence", () => {
  it("persists explicit keyboard resize per session and restores it after store reset", () => {
    const { result, unmount } = renderHook(() => useResizableInlinePanel(SESSION));

    // Default 600 + one ArrowLeft step (20px) = 620, persisted under the
    // session key.
    const afterNudge = nudgeWiderOnce(result);
    expect(afterNudge).toBe(620);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(620);

    unmount();
    resetWidthStoreForTesting();
    const restored = renderHook(() => useResizableInlinePanel(SESSION));

    // The saved manual width wins over the viewport-derived default of 600.
    expect(restored.result.current.panelWidth).toBe(620);
    restored.unmount();
  });

  it("scopes the saved width to its root-tree key: a different tree uses the default", () => {
    const rootTreeKey = "conv_root";
    const first = renderHook(() => useResizableInlinePanel(rootTreeKey));
    expect(nudgeWiderOnce(first.result)).toBe(620);
    expect(readSessionWorkspaceState(rootTreeKey).widthPx).toBe(620);
    first.unmount();

    // A second root tree has no saved width, so it falls back to the
    // viewport-derived default (600) rather than inheriting the first's 620.
    const second = renderHook(() => useResizableInlinePanel("conv_other_root"));
    expect(second.result.current.panelWidth).toBe(600);
    expect(readSessionWorkspaceState("conv_other_root").widthPx).toBeUndefined();
    second.unmount();
  });

  it("resizes the incoming session even before its width-store effect runs", () => {
    const from = "conv_width_from";
    const to = "conv_width_to";
    writeSessionWorkspaceState(from, { widthPx: 320 });
    writeSessionWorkspaceState(to, { widthPx: 420 });
    const { rerender } = renderHook(
      ({ sessionId }) => {
        const panel = useResizableInlinePanel(sessionId);
        useLayoutEffect(() => {
          if (sessionId === to) {
            panel.handleProps.onKeyDown({
              key: "ArrowLeft",
              preventDefault: () => {},
            } as React.KeyboardEvent);
          }
        }, [sessionId]); // eslint-disable-line react-hooks/exhaustive-deps
        return panel;
      },
      { initialProps: { sessionId: from } },
    );

    rerender({ sessionId: to });

    expect(readSessionWorkspaceState(from).widthPx).toBe(320);
    expect(readSessionWorkspaceState(to).widthPx).toBe(440);
  });

  it("re-derives from the preference on resize: clamps down on shrink, springs back on widen", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));

    // Establish a persisted preference of 620 (default 600 + one ArrowLeft step).
    expect(nudgeWiderOnce(result)).toBe(620);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(620);

    // Shrinking the viewport clamps the live width to the chat-preserving
    // ceiling (700 - 480 chat - 8 gap = 212). The chat's 480 floor wins over
    // the panel's own 240 comfort minimum, so the panel yields below 240 rather
    // than squeeze the chat. The saved 620 preference is untouched.
    setInnerWidth(700);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(212);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(620);

    // Widening again re-derives from the preference, restoring 620 in-session.
    setInnerWidth(2000);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(620);
  });
});

describe("useResizableInlinePanel width in a wider window", () => {
  it("gives the default width the panel takes once the window grows by it", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));
    // 900px wide: 506px more makes 1406px, whose default is 0.36 * 1406 = 506.
    setInnerWidth(900);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.widthInWiderWindow()).toBe(506);
    // The default stays in its [420, 600] band.
    setInnerWidth(2000);
    expect(result.current.widthInWiderWindow()).toBe(600);
    setInnerWidth(600);
    expect(result.current.widthInWiderWindow()).toBe(420);
  });

  it("renders the reported width on every open of a window that grows and shrinks back", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));
    const resizeTo = (px: number) => {
      setInnerWidth(px);
      act(() => window.dispatchEvent(new Event("resize")));
    };
    resizeTo(960);
    for (let open = 0; open < 2; open += 1) {
      const reported = result.current.widthInWiderWindow();
      expect(reported).toBe(540);
      resizeTo(960 + reported);
      expect(result.current.panelWidth).toBe(reported);
      resizeTo(960);
      expect(result.current.panelWidth).toBe(420);
    }
  });

  it("gives the user's width, even while a narrow window squeezes the panel", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));
    expect(nudgeWiderOnce(result)).toBe(620);

    setInnerWidth(1000);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(512);
    expect(result.current.widthInWiderWindow()).toBe(620);
  });
});

describe("useResizableInlinePanel reserved width (sidebar)", () => {
  it("fits beside a Canvas conversation without losing the preferred panel width", () => {
    setInnerWidth(1440);
    const { result, rerender } = renderHook(
      ({ reserved }) => useResizableInlinePanel(SESSION, undefined, reserved, true, 380),
      { initialProps: { reserved: 0 } },
    );
    const preferred = nudgeWiderOnce(result);
    rerender({ reserved: 750 });
    expect(result.current.panelWidth).toBe(302);
    expect(result.current.preferredContentWidth).toBe(preferred + 380 + 8);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(preferred);
    rerender({ reserved: 0 });
    expect(result.current.panelWidth).toBe(preferred);
  });

  // `reservedPx` is the open sidebar's width. It must tighten the ceiling
  // (keeping the chat at its 480px minimum) without overwriting the user's
  // preferred width, so collapsing the sidebar gives the width straight back.
  it("caps at the sidebar-aware ceiling and restores the preference when it collapses", () => {
    setInnerWidth(1400);
    // Drag the panel out to its sidebar-collapsed ceiling: 1400 - 480 - 8 = 912.
    const collapsed = renderHook(() =>
      useResizableInlinePanel(SESSION, undefined, /* reservedPx */ 0),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 0 })));
    act(() =>
      collapsed.result.current.handleProps.onMouseDown({
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 100 })));
    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(collapsed.result.current.panelWidth).toBe(912);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(912);
    collapsed.unmount();

    // Sidebar open (320px): the ceiling drops to 1400 - 320 - 480 - 8 = 592, so
    // the rendered width is squeezed but the saved preference is untouched.
    const open = renderHook(() => useResizableInlinePanel(SESSION, undefined, 320));
    expect(open.result.current.panelWidth).toBe(592);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(912);
    open.unmount();

    // Collapsing restores the full preferred width.
    const reopened = renderHook(() => useResizableInlinePanel(SESSION, undefined, 0));
    expect(reopened.result.current.panelWidth).toBe(912);
    reopened.unmount();
  });

  it("leaves the chat its 480px minimum with the sidebar open", () => {
    setInnerWidth(1400);
    // A preference far wider than the sidebar-open ceiling allows.
    const { result, unmount } = renderHook(() => useResizableInlinePanel(SESSION, undefined, 320));
    act(() => {
      for (let i = 0; i < 60; i++) {
        result.current.handleProps.onKeyDown({
          key: "ArrowLeft",
          preventDefault: () => {},
        } as React.KeyboardEvent);
      }
    });
    // 1400 - 320 sidebar - 8 gap - panel >= 480 for the chat.
    expect(1400 - 320 - result.current.panelWidth - 8).toBeGreaterThanOrEqual(480);
    unmount();
  });

  it("keeps the chat >= 480px when the viewport shrinks with both sidebars open", () => {
    // The reported bug: with the left sidebar open (reserved) AND the rail wide,
    // shrinking the window let the chat fall under 480 — the panel's own 240
    // comfort minimum was overriding the chat-preserving ceiling, and a resize
    // that didn't move the stored width never re-rendered. The chat floor must
    // win and the recompute must fire on every resize.
    setInnerWidth(1400);
    const reservedPx = 320; // open left sidebar
    const { result, rerender } = renderHook(
      ({ reserved }) => useResizableInlinePanel(SESSION, undefined, reserved),
      { initialProps: { reserved: reservedPx } },
    );
    // Drag the rail out to its widest at this viewport.
    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 0 })));
    act(() => window.dispatchEvent(new MouseEvent("mouseup")));

    // Now shrink the viewport hard. Even though the stored (no-reserve) width may
    // still fit its own ceiling, the render-time reserve clamp must re-run.
    setInnerWidth(1000);
    act(() => window.dispatchEvent(new Event("resize")));
    rerender({ reserved: reservedPx });
    // chat = viewport - sidebar - gap - panel.
    expect(1000 - reservedPx - 8 - result.current.panelWidth).toBeGreaterThanOrEqual(480);
  });
});

describe("useResizableInlinePanel drag overlay", () => {
  const overlaySelector = () =>
    [...document.body.children].find(
      (c): c is HTMLElement =>
        c instanceof HTMLElement && c.style.position === "fixed" && c.style.zIndex === "2147483647",
    ) ?? null;

  it("ignores drag input while persistence is disabled for a tentative key", () => {
    const sessionId = "conv_tentative";
    const { result, unmount } = renderHook(() =>
      useResizableInlinePanel(sessionId, undefined, 0, false),
    );
    const initialWidth = result.current.panelWidth;
    expect(result.current.handleProps["aria-disabled"]).toBe(true);
    expect(result.current.handleProps.tabIndex).toBe(-1);

    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    expect(overlaySelector()).toBeNull();

    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 100 }));
      window.dispatchEvent(new MouseEvent("mouseup"));
    });
    expect(result.current.panelWidth).toBe(initialWidth);
    expect(readSessionWorkspaceState(sessionId).widthPx).toBeUndefined();
    unmount();
  });

  it("restores and does not persist a drag when its key becomes tentative", async () => {
    const sessionId = "conv_mid_drag";
    const { result, rerender, unmount } = renderHook(
      ({ persistEnabled }) => useResizableInlinePanel(sessionId, undefined, 0, persistEnabled),
      { initialProps: { persistEnabled: true } },
    );

    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 })));
    await waitFor(() => expect(result.current.panelWidth).toBe(800));
    expect(readSessionWorkspaceState(sessionId).widthPx).toBeUndefined();

    rerender({ persistEnabled: false });
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1000 }));
      window.dispatchEvent(new MouseEvent("mouseup"));
    });
    expect(result.current.panelWidth).toBe(600);
    rerender({ persistEnabled: true });
    expect(result.current.panelWidth).toBe(600);
    expect(readSessionWorkspaceState(sessionId).widthPx).toBeUndefined();
    unmount();
  });

  it.each([
    [false, true],
    [true, true],
    [false, false],
  ])(
    "does not carry a drag across a session switch (same root: %s, pending: %s)",
    async (sameRoot, pending) => {
      const from = "conv_drag_from";
      const to = sameRoot ? from : "conv_drag_to";
      writeSessionWorkspaceState(from, { widthPx: 320 });
      if (!sameRoot) writeSessionWorkspaceState(to, { widthPx: 420 });
      const { result, rerender } = renderHook(
        ({ sessionId, persistEnabled }) =>
          useResizableInlinePanel(sessionId, undefined, 0, persistEnabled),
        { initialProps: { sessionId: from, persistEnabled: true } },
      );
      act(() =>
        result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
      );
      act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 })));
      await waitFor(() => expect(result.current.panelWidth).toBe(800));
      if (pending) rerender({ sessionId: to, persistEnabled: false });
      rerender({ sessionId: to, persistEnabled: true });
      expect(result.current.panelWidth).toBe(sameRoot ? 320 : 420);
      act(() => {
        window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1300 }));
        window.dispatchEvent(new MouseEvent("mouseup"));
      });
      expect(readSessionWorkspaceState(from).widthPx).toBe(320);
      expect(readSessionWorkspaceState(to).widthPx).toBe(sameRoot ? 320 : 420);
      expect(result.current.isDragging).toBe(false);
      expect(overlaySelector()).toBeNull();
    },
  );

  it("mounts a full-window overlay during a drag so mouseup isn't lost to an iframe", () => {
    // The panel sits beside the sandboxed HTML-preview iframe. Without an
    // overlay, dragging over the frame routes mousemove/mouseup into it and the
    // parent never sees the release, so the drag sticks to the cursor.
    const { result, unmount } = renderHook(() => useResizableInlinePanel(SESSION));
    expect(overlaySelector()).toBeNull();

    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    expect(result.current.isDragging).toBe(true);
    const overlay = overlaySelector();
    expect(overlay).not.toBeNull();
    expect(overlay?.style.cursor).toBe("col-resize");

    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(result.current.isDragging).toBe(false);
    expect(overlaySelector()).toBeNull();
    unmount();
  });

  it("removes the overlay if unmounted mid-drag", () => {
    const { result, unmount } = renderHook(() => useResizableInlinePanel(SESSION));
    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    expect(overlaySelector()).not.toBeNull();

    // Panel closes (e.g. tab switch) while still dragging — cleanup must not
    // leave the transparent overlay swallowing every click on the page.
    unmount();
    expect(overlaySelector()).toBeNull();
  });

  it("ends a drag on window blur and allows another resize", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));
    const start = () =>
      act(() =>
        result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
      );

    start();
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 }));
      window.dispatchEvent(new Event("blur"));
    });
    expect(result.current.isDragging).toBe(false);
    expect(overlaySelector()).toBeNull();
    expect(document.body.style.cursor).toBe("");
    expect(document.body.style.userSelect).toBe("");
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(800);

    start();
    expect(overlaySelector()).not.toBeNull();
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1100 }));
      window.dispatchEvent(new MouseEvent("mouseup"));
    });
    expect(overlaySelector()).toBeNull();
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(900);
  });
});

describe("useResizableInlinePanel drag writes", () => {
  // A rail as the panels render it: the edge handle sits in the inner column, which
  // is the rail's child and 1px narrower than it (the tabs rail's border).
  function mountRail() {
    const rail = document.createElement("aside");
    rail.style.width = "500px";
    rail.style.setProperty("--omnigent-reserved-width", "500px");
    const inner = document.createElement("div");
    inner.setAttribute("data-workspace-panel-inner", "");
    inner.style.width = "calc(500px - 1px)";
    const handle = document.createElement("div");
    inner.append(handle);
    rail.append(inner);
    const header = document.createElement("header");
    header.style.setProperty("--workspace-panel-offset", "500px");
    document.body.append(rail, header);
    rail.getBoundingClientRect = () => ({ width: 500 }) as DOMRect;
    inner.getBoundingClientRect = () => ({ width: 499 }) as DOMRect;
    return { rail, inner, handle, header, remove: () => (rail.remove(), header.remove()) };
  }

  const nextFrame = () =>
    act(
      () =>
        new Promise<void>((resolve) => {
          requestAnimationFrame(() => resolve());
        }),
    );

  it("moves the rail and header without re-rendering, then commits once on mouseup", async () => {
    const { rail, inner, handle, header, remove } = mountRail();
    let renders = 0;
    const { result, unmount } = renderHook(() => {
      renders += 1;
      return useResizableInlinePanel(SESSION);
    });
    result.current.headerOffsetRef.current = header;
    const before = result.current.panelWidth;
    act(() =>
      result.current.handleProps.onMouseDown({
        preventDefault: () => {},
        currentTarget: handle,
      } as unknown as React.MouseEvent),
    );
    const rendersAtStart = renders;
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 })));
    await nextFrame();
    expect(rail.style.width).toBe("800px");
    expect(rail.style.getPropertyValue("--omnigent-reserved-width")).toBe("800px");
    expect(inner.style.width).toBe("799px");
    expect(header.style.getPropertyValue("--workspace-panel-offset")).toBe("800px");
    expect(result.current.panelWidth).toBe(before);
    expect(renders).toBe(rendersAtStart);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBeUndefined();

    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(result.current.panelWidth).toBe(800);
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(800);
    unmount();
    remove();
  });

  function startDrag(handle: HTMLElement, header: HTMLElement) {
    const hook = renderHook(() => useResizableInlinePanel(SESSION));
    hook.result.current.headerOffsetRef.current = header;
    act(() =>
      hook.result.current.handleProps.onMouseDown({
        preventDefault: () => {},
        currentTarget: handle,
      } as unknown as React.MouseEvent),
    );
    return hook;
  }

  const moveTo = async (clientX: number) => {
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX })));
    await nextFrame();
  };

  it("hands the panel back to React once it re-renders the rail mid-drag", async () => {
    const { rail, inner, handle, header, remove } = mountRail();
    const { result, unmount } = startDrag(handle, header);
    await moveTo(1200);
    expect(rail.style.width).toBe("800px");

    // Maximizing renders the rail without a width and its inner column at full width.
    rail.style.removeProperty("width");
    rail.style.removeProperty("--omnigent-reserved-width");
    inner.style.width = "100%";
    await moveTo(1100);
    expect(rail.style.width).toBe("");
    expect(rail.style.getPropertyValue("--omnigent-reserved-width")).toBe("");
    expect(inner.style.width).toBe("100%");
    // The header still holds the drag's value, so it goes back to what React rendered.
    expect(header.style.getPropertyValue("--workspace-panel-offset")).toBe("500px");
    await waitFor(() => expect(result.current.panelWidth).toBe(900));

    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(rail.style.width).toBe("");
    expect(inner.style.width).toBe("100%");
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(900);
    unmount();
    remove();
  });

  it("restores only what React hasn't re-rendered when a drag is torn down", async () => {
    const { rail, inner, handle, header, remove } = mountRail();
    const innerRendered = inner.style.width;
    const { unmount } = startDrag(handle, header);
    await moveTo(1200);
    expect(inner.style.width).toBe("799px");

    // Switching to a session whose rail is closed renders its width as 0 before the drag ends.
    rail.style.width = "0px";
    unmount();
    expect(rail.style.width).toBe("0px");
    expect(rail.style.getPropertyValue("--omnigent-reserved-width")).toBe("500px");
    expect(inner.style.width).toBe(innerRendered);
    expect(header.style.getPropertyValue("--workspace-panel-offset")).toBe("500px");
    expect(readSessionWorkspaceState(SESSION).widthPx).toBeUndefined();
    remove();
  });

  it("sets state every frame for a caller whose layout follows the width live", async () => {
    const { rail, handle, remove } = mountRail();
    const { result, unmount } = renderHook(() =>
      useResizableInlinePanel(SESSION, undefined, 0, true, undefined, true),
    );
    act(() =>
      result.current.handleProps.onMouseDown({
        preventDefault: () => {},
        currentTarget: handle,
      } as unknown as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 })));
    await waitFor(() => expect(result.current.panelWidth).toBe(800));
    expect(rail.style.width).toBe("500px");
    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(readSessionWorkspaceState(SESSION).widthPx).toBe(800);
    unmount();
    remove();
  });
});
