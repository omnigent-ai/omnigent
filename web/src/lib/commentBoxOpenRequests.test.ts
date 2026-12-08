import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useOneOpenCommentBox } from "./commentBoxOpenRequests";

describe("useOneOpenCommentBox", () => {
  function box(name: string, expanded = false) {
    const fold = vi.fn();
    const view = renderHook(
      ({ open }: { open: boolean }) => useOneOpenCommentBox(name, open, fold),
      { initialProps: { open: expanded } },
    );
    return { fold, open: () => view.rerender({ open: true }), unmount: view.unmount };
  }

  it("folds the other boxes for the same draft when one opens", () => {
    const top = box("draft-a");
    const footer = box("draft-a");
    top.open();
    expect(footer.fold).toHaveBeenCalledTimes(1);
    expect(top.fold).not.toHaveBeenCalled();
    footer.open();
    expect(top.fold).toHaveBeenCalledTimes(1);
  });

  it("leaves another draft's box, and an unmounted one, alone", () => {
    const top = box("draft-a");
    const other = box("draft-b");
    const gone = box("draft-a");
    gone.unmount();
    top.open();
    expect(other.fold).not.toHaveBeenCalled();
    expect(gone.fold).not.toHaveBeenCalled();
  });

  it("does nothing for a box without a draft name", () => {
    const fold = vi.fn();
    const named = box("draft-a");
    renderHook(() => useOneOpenCommentBox(undefined, true, fold));
    expect(named.fold).not.toHaveBeenCalled();
  });
});
