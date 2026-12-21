import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  closeSpaceComposerDock,
  spaceComposerPosition,
  spaceDraftLabel,
  openSpaceComposerDock,
  reopenSpaceComposerDock,
  resetSpaceComposerDock,
  setSpaceComposerDockElement,
  spaceComposerEditorCap,
  spaceComposerScrollBudget,
  thenCloseSpaceComposerDock,
  useSpaceComposerDock,
  useSpaceComposerDockTarget,
  useSessionDraftSummary,
} from "./spaceComposerDock";
import type { Comment } from "@/hooks/useComments";
import { clearSessionDrafts, setSessionDraft } from "./sessionDrafts";

const AREA = { width: 1000, height: 800 };

const reviewComment = {
  id: "review",
  conversation_id: "conv_review",
  path: "src/app.ts",
  body: "Rename this",
  status: "draft",
  start_index: 0,
  end_index: 0,
  created_at: 1,
  updated_at: 1,
  created_by: null,
  anchor_content: null,
  anchor_metadata: {
    pr_url: "https://github.example.com/acme/app/pull/1",
    side: "RIGHT",
    line: 4,
    head_sha: "a".repeat(40),
    base_sha: "b".repeat(40),
  },
} as Comment;
const SIZE = { width: 500, height: 200 };

afterEach(() => {
  resetSpaceComposerDock();
  clearSessionDrafts();
});

describe("where the composer popover goes in the space", () => {
  it("sits below the selection, centered on it", () => {
    expect(spaceComposerPosition(AREA, { x: 400, y: 100, width: 200, height: 20 }, SIZE)).toEqual({
      left: 250,
      top: 128,
    });
  });

  it("flips above the selection when there's no room below", () => {
    expect(spaceComposerPosition(AREA, { x: 400, y: 700, width: 200, height: 20 }, SIZE)).toEqual({
      left: 250,
      top: 492,
    });
  });

  it("stays inside the space at its edges", () => {
    expect(spaceComposerPosition(AREA, { x: 0, y: 10, width: 40, height: 10 }, SIZE)).toEqual({
      left: 8,
      top: 28,
    });
    expect(spaceComposerPosition(AREA, { x: 980, y: 10, width: 20, height: 10 }, SIZE).left).toBe(
      492,
    );
  });

  it("falls back to the bottom when it fits neither below nor above", () => {
    const small = { width: 600, height: 300 };
    expect(spaceComposerPosition(small, { x: 100, y: 120, width: 100, height: 20 }, SIZE)).toEqual({
      left: 8,
      top: 92,
    });
  });

  it("keeps a popover taller than the space at the top edge, for its scroll caps to fit", () => {
    expect(
      spaceComposerPosition(
        { width: 600, height: 300 },
        { x: 100, y: 120, width: 100, height: 20 },
        { width: 500, height: 900 },
      ),
    ).toEqual({ left: 8, top: 8 });
  });

  it("opens at the bottom center without a selection", () => {
    expect(spaceComposerPosition(AREA, null, SIZE)).toEqual({ left: 250, top: 592 });
  });
});

describe("the composer's scroll caps in the popover", () => {
  const region = (shown: number, content = shown) => ({ shown, content });

  it("let a draft that fits show in full", () => {
    // 600 of room, 200 of it the composer's fixed rows: quotes and attachments fit.
    expect(spaceComposerScrollBudget(600, 500, region(200), region(100))).toEqual({
      input: 400,
      attachments: 400,
    });
  });

  it("shrink an oversized draft's quotes and attachments so the whole popover fits", () => {
    const budget = spaceComposerScrollBudget(400, 950, region(500), region(250));
    // The fixed rows (Send among them) take 200; the rest share 200.
    expect(budget).toEqual({ input: 120, attachments: 80 });
    // Measured again once capped (shown at the caps, the content unchanged): the same caps.
    expect(spaceComposerScrollBudget(400, 400, region(120, 500), region(80, 250))).toEqual(budget);
  });

  it("give the room a short draft doesn't use to the attachments", () => {
    expect(spaceComposerScrollBudget(400, 560, region(60), region(400))).toEqual({
      input: 60,
      attachments: 240,
    });
  });

  it("never cap the input below a usable height", () => {
    expect(spaceComposerScrollBudget(150, 600, region(300), region(0)).input).toBe(48);
  });

  it("leave the input region's padding and quotes out of the editor's cap, down to one line", () => {
    expect(spaceComposerEditorCap(180, 16)).toBe(164);
    expect(spaceComposerEditorCap(60, 200)).toBe(24);
  });
});

describe("the composer dock", () => {
  const element = document.createElement("div");

  it("gives the session page a target only while open, for that session", () => {
    const target = renderHook(({ id }) => useSpaceComposerDockTarget(id), {
      initialProps: { id: "conv_a" as string | null },
    });
    act(() => {
      openSpaceComposerDock("conv_a", "g1", { x: 1, y: 2, width: 3, height: 4 });
      setSpaceComposerDockElement(element);
    });
    expect(target.result.current).toBe(element);
    target.rerender({ id: "conv_b" });
    expect(target.result.current).toBeNull();
    target.rerender({ id: "conv_a" });
    act(() => closeSpaceComposerDock());
    expect(target.result.current).toBeNull();
  });

  it("closes after a send or a skill sent from it, passing the arguments and result through", () => {
    openSpaceComposerDock("conv_a", "g1", null);
    const send = vi.fn();
    thenCloseSpaceComposerDock(send)("Make it bars", undefined);
    expect(send).toHaveBeenCalledExactlyOnceWith("Make it bars", undefined);
    expect(useSpaceComposerDock.getState().open).toBe(false);

    openSpaceComposerDock("conv_a", "g1", null);
    const skill = vi.fn((_name: string, _args: string) => false);
    expect(thenCloseSpaceComposerDock(skill)("review", "the chart")).toBe(false);
    expect(skill).toHaveBeenCalledExactlyOnceWith("review", "the chart");
    expect(useSpaceComposerDock.getState().open).toBe(false);
  });

  it("reopens where it last was, and at the bottom for another space", () => {
    const anchor = { x: 1, y: 2, width: 3, height: 4 };
    openSpaceComposerDock("conv_a", "g1", anchor);
    closeSpaceComposerDock();
    reopenSpaceComposerDock("conv_a", "g1");
    expect(useSpaceComposerDock.getState()).toMatchObject({ open: true, anchor });
    reopenSpaceComposerDock("conv_a", "g2");
    expect(useSpaceComposerDock.getState()).toMatchObject({ open: true, anchor: null });
  });

  it("counts the session draft's quote cards for its badge", () => {
    const summary = renderHook(() => useSessionDraftSummary("conv_a"));
    expect(summary.result.current).toEqual({ quotes: 0, any: false });
    act(() =>
      setSessionDraft("conv_a", {
        text: "> One\n\n> Two\n\nBoth",
        files: [],
        replyDraft: {
          version: 1,
          quotes: [
            { before: "", text: "One" },
            { before: "", text: "Two" },
          ],
          text: "Both",
        },
      }),
    );
    expect(summary.result.current).toEqual({ quotes: 2, any: true });

    // A draft holding only review comments counts too.
    const comments = renderHook(() => useSessionDraftSummary("conv_review"));
    act(() =>
      setSessionDraft("conv_review", { text: "", files: [], reviewComments: [reviewComment] }),
    );
    expect(comments.result.current).toEqual({ quotes: 0, any: true });
    expect(spaceDraftLabel(2)).toBe("Draft · 2 quotes");
    expect(spaceDraftLabel(1)).toBe("Draft · 1 quote");
    expect(spaceDraftLabel(0)).toBe("Draft");
  });
});
