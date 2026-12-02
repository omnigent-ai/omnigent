import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  closeGadgetComposerDock,
  gadgetComposerPosition,
  gadgetDraftLabel,
  openGadgetComposerDock,
  reopenGadgetComposerDock,
  resetGadgetComposerDock,
  setGadgetComposerDockElement,
  thenCloseGadgetComposerDock,
  useGadgetComposerDock,
  useGadgetComposerDockTarget,
  useSessionDraftSummary,
} from "./gadgetComposerDock";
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
  resetGadgetComposerDock();
  clearSessionDrafts();
});

describe("where the composer popover goes in the gadget", () => {
  it("sits below the selection, centered on it", () => {
    expect(gadgetComposerPosition(AREA, { x: 400, y: 100, width: 200, height: 20 }, SIZE)).toEqual({
      left: 250,
      top: 128,
    });
  });

  it("flips above the selection when there's no room below", () => {
    expect(gadgetComposerPosition(AREA, { x: 400, y: 700, width: 200, height: 20 }, SIZE)).toEqual({
      left: 250,
      top: 492,
    });
  });

  it("stays inside the gadget at its edges", () => {
    expect(gadgetComposerPosition(AREA, { x: 0, y: 10, width: 40, height: 10 }, SIZE)).toEqual({
      left: 8,
      top: 28,
    });
    expect(gadgetComposerPosition(AREA, { x: 980, y: 10, width: 20, height: 10 }, SIZE).left).toBe(
      492,
    );
  });

  it("falls back to the bottom when it fits neither below nor above", () => {
    const small = { width: 600, height: 300 };
    expect(gadgetComposerPosition(small, { x: 100, y: 120, width: 100, height: 20 }, SIZE)).toEqual(
      { left: 8, top: 92 },
    );
  });

  it("opens at the bottom center without a selection", () => {
    expect(gadgetComposerPosition(AREA, null, SIZE)).toEqual({ left: 250, top: 592 });
  });
});

describe("the composer dock", () => {
  const element = document.createElement("div");

  it("gives the session page a target only while open, for that session", () => {
    const target = renderHook(({ id }) => useGadgetComposerDockTarget(id), {
      initialProps: { id: "conv_a" as string | null },
    });
    act(() => {
      openGadgetComposerDock("conv_a", "g1", { x: 1, y: 2, width: 3, height: 4 });
      setGadgetComposerDockElement(element);
    });
    expect(target.result.current).toBe(element);
    target.rerender({ id: "conv_b" });
    expect(target.result.current).toBeNull();
    target.rerender({ id: "conv_a" });
    act(() => closeGadgetComposerDock());
    expect(target.result.current).toBeNull();
  });

  it("closes after a send or a skill sent from it, passing the arguments through", () => {
    openGadgetComposerDock("conv_a", "g1", null);
    const send = vi.fn();
    thenCloseGadgetComposerDock(send)("Make it bars", undefined);
    expect(send).toHaveBeenCalledExactlyOnceWith("Make it bars", undefined);
    expect(useGadgetComposerDock.getState().open).toBe(false);

    openGadgetComposerDock("conv_a", "g1", null);
    const skill = vi.fn();
    thenCloseGadgetComposerDock(skill)("review", "the chart");
    expect(skill).toHaveBeenCalledExactlyOnceWith("review", "the chart");
    expect(useGadgetComposerDock.getState().open).toBe(false);
  });

  it("reopens where it last was, and at the bottom for another gadget", () => {
    const anchor = { x: 1, y: 2, width: 3, height: 4 };
    openGadgetComposerDock("conv_a", "g1", anchor);
    closeGadgetComposerDock();
    reopenGadgetComposerDock("conv_a", "g1");
    expect(useGadgetComposerDock.getState()).toMatchObject({ open: true, anchor });
    reopenGadgetComposerDock("conv_a", "g2");
    expect(useGadgetComposerDock.getState()).toMatchObject({ open: true, anchor: null });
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
    expect(gadgetDraftLabel(2)).toBe("Draft · 2 quotes");
    expect(gadgetDraftLabel(1)).toBe("Draft · 1 quote");
    expect(gadgetDraftLabel(0)).toBe("Draft");
  });
});
