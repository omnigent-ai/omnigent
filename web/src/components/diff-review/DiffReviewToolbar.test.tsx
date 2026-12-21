// The review toolbar's status slot: a source's progress starts the controls anchored right,
// after the line counts at the left, so the counts and every control keep their place as it
// comes and goes.

import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";

import { diffReviewCommands } from "./diffReviewCommands";
import { DEFAULT_DIFF_REVIEW_FILTERS, type LineBreakdown } from "./diffReviewModel";
import { DiffReviewToolbar, DiffReviewToolbarProgress } from "./DiffReviewToolbar";
import type { ViewedProgress } from "./viewedFiles";

/** One TypeScript file's worth of line counts. */
function breakdownOf(additions: number, deletions: number): LineBreakdown {
  return {
    totals: { files: 1, additions, deletions },
    notViewed: { files: 1, additions, deletions },
    languages: [{ language: "TypeScript", files: 1, additions, deletions }],
  };
}

function toolbar(active: boolean) {
  return (
    <TooltipProvider>
      <DiffReviewToolbar
        commands={[]}
        fileCount={2}
        breakdown={breakdownOf(126, 125)}
        languagesOpen={false}
        setLanguagesOpen={() => {}}
        filters={DEFAULT_DIFF_REVIEW_FILTERS}
        dispatchFilter={() => {}}
        languages={[]}
        testCount={0}
        generatedCount={0}
        filtersOpen={false}
        setFiltersOpen={() => {}}
        status={<DiffReviewToolbarProgress label="Loading review threads" active={active} />}
        extra={<button type="button">Find in changes</button>}
      />
    </TooltipProvider>
  );
}

describe("DiffReviewToolbar's status", () => {
  it("shows a spinner named by its label first of the controls, after the line counts", () => {
    render(toolbar(true));
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Loading review threads");
    const lineCounts = screen.getByTestId("diff-review-line-counts");
    expect(lineCounts).toHaveTextContent("+126−125");
    // What changed reads at the left; the status starts the controls anchored to the right.
    expect(
      lineCounts.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(status.parentElement).toHaveClass("ml-auto");
    // It comes before the source's own controls, which follow it at the right.
    const find = screen.getByRole("button", { name: "Find in changes" });
    expect(status.compareDocumentPosition(find) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("keeps an empty live region of the spinner's size while idle, so nothing rewraps", () => {
    const { rerender } = render(toolbar(false));
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();
    // The same box idle and busy: a wrapping toolbar breaks its rows at the same place.
    expect(status).toHaveClass("size-3.5", "shrink-0");
    rerender(toolbar(true));
    expect(screen.getByRole("status")).toBe(status);
    expect(status).toHaveTextContent("Loading review threads");
  });
});

describe("DiffReviewToolbar's owned files filter", () => {
  /** The toolbar with the shared filter and owned-files commands, the latter `only` or not. */
  const ownedToolbar = (only: boolean, setOnly: (only: boolean) => void) => {
    const dispatchFilter = vi.fn();
    const commands = diffReviewCommands({
      treeShown: false,
      toggleTree: () => {},
      searchFiles: () => {},
      filtersActive: only,
      openFilters: () => {},
      listedFileCount: 2,
      openLanguageBreakdown: () => {},
      stepChange: () => {},
      stepFile: () => {},
      ownedFiles: { only, count: 2, setOnly },
      testFileView: "all",
      setTestFileView: () => {},
      layout: "unified",
      ignoreWhitespace: false,
      wrapLines: false,
      allCollapsed: false,
      canCollapse: false,
      fileOrder: "path",
      setFileOrder: () => {},
      toggleAllFiles: () => {},
    }).filter((command) => command.id === "filter-files" || command.id === "toggle-owned-files");
    render(
      <TooltipProvider>
        <DiffReviewToolbar
          commands={commands}
          fileCount={2}
          breakdown={breakdownOf(1, 0)}
          languagesOpen={false}
          setLanguagesOpen={() => {}}
          filters={DEFAULT_DIFF_REVIEW_FILTERS}
          dispatchFilter={dispatchFilter}
          languages={[]}
          testCount={0}
          generatedCount={0}
          filtersOpen
          setFiltersOpen={() => {}}
        />
      </TooltipProvider>,
    );
    return dispatchFilter;
  };

  it("turns the filter on and off through the shared command, not its own dispatch", async () => {
    const user = userEvent.setup();
    const setOnly = vi.fn();
    const dispatchFilter = ownedToolbar(false, setOnly);
    const item = screen.getByRole("menuitemcheckbox", { name: "Show only files you own (2)" });
    expect(item).toHaveAttribute("aria-checked", "false");
    await user.click(item);
    expect(setOnly).toHaveBeenLastCalledWith(true);

    cleanup();
    const dispatchWhenOn = ownedToolbar(true, setOnly);
    const checked = screen.getByRole("menuitemcheckbox", { name: "Show only files you own (2)" });
    expect(checked).toHaveAttribute("aria-checked", "true");
    await user.click(checked);
    expect(setOnly).toHaveBeenLastCalledWith(false);
    expect(dispatchFilter).not.toHaveBeenCalled();
    expect(dispatchWhenOn).not.toHaveBeenCalled();
  });

  it("offers no owned files row without the command", () => {
    render(toolbar(false));
    expect(screen.queryByRole("menuitemcheckbox", { name: /files you own/ })).toBeNull();
  });
});

describe("DiffReviewToolbar's line counts in a narrow review", () => {
  it("stays a button that opens the breakdown when the view controls fold into a menu", async () => {
    const user = userEvent.setup();
    const setLanguagesOpen = vi.fn();
    const commands = diffReviewCommands({
      treeShown: false,
      toggleTree: () => {},
      searchFiles: () => {},
      filtersActive: false,
      openFilters: () => {},
      listedFileCount: 1,
      openLanguageBreakdown: () => {},
      stepChange: () => {},
      stepFile: () => {},
      testFileView: "all",
      setTestFileView: () => {},
      layout: "unified",
      ignoreWhitespace: false,
      wrapLines: false,
      allCollapsed: false,
      canCollapse: false,
      fileOrder: "path",
      setFileOrder: () => {},
      toggleAllFiles: () => {},
      // The tree toggle opens its own popover; this toolbar shows the rest.
    }).filter((command) => command.id !== "toggle-tree");
    render(
      <TooltipProvider>
        <DiffReviewToolbar
          commands={commands}
          fileCount={1}
          breakdown={breakdownOf(12, 3)}
          languagesOpen={false}
          setLanguagesOpen={setLanguagesOpen}
          filters={DEFAULT_DIFF_REVIEW_FILTERS}
          dispatchFilter={() => {}}
          languages={[]}
          testCount={0}
          generatedCount={0}
          filtersOpen={false}
          setFiltersOpen={() => {}}
          compact
        />
      </TooltipProvider>,
    );
    expect(screen.getByRole("button", { name: "More view options" })).toBeInTheDocument();
    // Narrow, the filters still lead; the test file toggle and collapsing fold into the menu.
    const bar = screen.getByRole("toolbar", { name: "Diff review" });
    expect([...bar.children].slice(0, 3)).toEqual([
      screen.getByRole("button", { name: "Filter changed files" }),
      bar.querySelector('[data-slot="separator"]'),
      screen.getByTestId("diff-review-file-count"),
    ]);
    // After the divider the count needs no inset of its own.
    expect(screen.getByTestId("diff-review-file-count")).not.toHaveClass("pl-1");
    expect(screen.queryByRole("button", { name: "Skip test files" })).toBeNull();
    await user.click(screen.getByTestId("diff-review-line-counts"));
    expect(setLanguagesOpen).toHaveBeenCalledWith(true);
  });
});

describe("DiffReviewToolbar's file count", () => {
  const toolbarWith = (
    counts: { fileCount: number; allFileCount?: number },
    viewed?: ViewedProgress,
  ) => (
    <TooltipProvider>
      <DiffReviewToolbar
        {...counts}
        {...(viewed ? { viewed } : {})}
        commands={[]}
        breakdown={breakdownOf(1, 0)}
        languagesOpen={false}
        setLanguagesOpen={() => {}}
        filters={DEFAULT_DIFF_REVIEW_FILTERS}
        dispatchFilter={() => {}}
        languages={[]}
        testCount={0}
        generatedCount={0}
        filtersOpen={false}
        setFiltersOpen={() => {}}
      />
    </TooltipProvider>
  );

  it("is the ring and the viewed count, first in the toolbar, where files can be marked", () => {
    render(toolbarWith({ fileCount: 6, allFileCount: 6 }, { viewed: 3, total: 6 }));
    const count = screen.getByTestId("diff-review-file-count");
    expect(screen.getByRole("toolbar").firstElementChild).toBe(count);
    expect(count).toHaveTextContent(/^3 \/ 6 viewed$/);
    const ring = within(count).getByRole("progressbar", { name: "3 of 6 files viewed" });
    expect(ring).toHaveAttribute("aria-valuenow", "3");
    expect(ring).toHaveAttribute("aria-valuemax", "6");
    expect(ring).toHaveAttribute("aria-valuetext", "3 of 6");
    // One count of files: no second ring elsewhere in the toolbar.
    expect(screen.getAllByRole("progressbar")).toHaveLength(1);
    cleanup();
  });

  it("notes how many files the filters leave listed, out of all the review's files", () => {
    render(toolbarWith({ fileCount: 4, allFileCount: 6 }, { viewed: 1, total: 6 }));
    const count = screen.getByTestId("diff-review-file-count");
    expect(count).toHaveTextContent("1 / 6 viewed · 4 shown");
    expect(within(count).getByText("4 files shown")).toHaveClass("sr-only");
    cleanup();
  });

  it("names one file in the singular", () => {
    render(toolbarWith({ fileCount: 1 }, { viewed: 0, total: 1 }));
    expect(screen.getByRole("progressbar", { name: "0 of 1 file viewed" })).toBeInTheDocument();
    cleanup();
  });

  it.each([
    ["can't keep marks", undefined],
    ["has no file to mark", { viewed: 0, total: 0 }],
  ])("is the plain count in a review that %s", (_label, viewed) => {
    render(toolbarWith({ fileCount: 2, allFileCount: 3 }, viewed));
    expect(screen.getByTestId("diff-review-file-count")).toHaveTextContent(/^2 files$/);
    expect(screen.queryByRole("progressbar")).toBeNull();
    cleanup();
  });
});
