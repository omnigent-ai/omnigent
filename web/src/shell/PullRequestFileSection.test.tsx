import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { parsePatchFiles, type FileDiffMetadata } from "@pierre/diffs";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as UsePullRequestsModule from "@/hooks/usePullRequests";
import type { PullRequestChangedFile } from "@/hooks/usePullRequests";
import type { ReviewThread } from "@/lib/pullRequestReviewThreads";
import { LARGE_DIFF_THRESHOLD, PullRequestFileSection } from "./PullRequestFileSection";

vi.mock("@/hooks/usePullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof UsePullRequestsModule>()),
  usePullRequestReviewThreadComposer: () => ({
    draft: { pending: false, anchor: null },
    stale: false,
    selectLines: vi.fn(),
    cancel: vi.fn(),
  }),
}));
// The annotations each diff render got; @pierre/diffs rebuilds its rows when their identity changes.
const renderedAnnotations = vi.hoisted(() => [] as unknown[]);
// Like @pierre/diffs: rows live in an open shadow root and are rebuilt on every
// render, then onPostRender runs. "Select lines" commits a reader selection.
vi.mock("@pierre/diffs/react", async () => {
  const { Fragment, createElement, useEffect, useRef } = await import("react");
  return {
    FileDiff: ({
      options,
      selectedLines,
      lineAnnotations,
    }: {
      options: {
        onPostRender?: (node: HTMLElement, instance: unknown, phase: string) => unknown;
        onLineSelectionEnd?: (range: unknown) => unknown;
      };
      selectedLines: unknown;
      lineAnnotations: unknown;
    }) => {
      renderedAnnotations.push(lineAnnotations);
      const host = useRef<HTMLElement>(null);
      useEffect(() => {
        const node = host.current!;
        const root = node.shadowRoot ?? node.attachShadow({ mode: "open" });
        root.innerHTML =
          '<div data-line="4" data-line-type="change-deletion"><span>const </span><span>old</span></div>' +
          '<div data-line="4" data-line-type="change-addition"><span>new</span></div>';
        options.onPostRender?.(node, {}, "post");
      });
      return createElement(
        Fragment,
        null,
        createElement(
          "button",
          {
            type: "button",
            onClick: () => options.onLineSelectionEnd?.({ start: 2, end: 3, side: "additions" }),
          },
          "Select lines",
        ),
        createElement("diffs-container", {
          ref: host,
          "data-testid": "diff",
          "data-selected": JSON.stringify(selectedLines ?? null),
        }),
      );
    },
  };
});

// A conversation on a line the stub diff doesn't place, so it counts without rendering a thread body.
const THREAD = {
  id: "t1",
  path: "src/app.ts",
  line: 2,
  side: "RIGHT",
  resolved: false,
  comments: { data: [] },
} as unknown as ReviewThread;

const FILE: PullRequestChangedFile = {
  path: "src/app.ts",
  name: "app.ts",
  status: "modified",
  lines_added: 1,
  lines_removed: 0,
  bytes: null,
  modified_at: null,
};

function renderSection(
  props: Partial<React.ComponentProps<typeof PullRequestFileSection>> = {},
  unifiedLineCount = 3,
) {
  const fileDiff = {
    name: FILE.path,
    type: "change",
    hunks: [{ unifiedLineCount }],
  } as unknown as FileDiffMetadata;
  const onToggleCollapsed = vi.fn();
  // Unplaced conversations render their own queries, so the section gets a query client.
  const queryClient = new QueryClient();
  const element = (overrides: typeof props) => (
    <QueryClientProvider client={queryClient}>
      <PullRequestFileSection
        file={FILE}
        fileDiff={fileDiff}
        options={{}}
        registerRef={() => {}}
        collapsed={false}
        onToggleCollapsed={onToggleCollapsed}
        threads={[]}
        threadContext={{
          conversationId: "conv",
          prUrl: "pr",
          account: null,
          canReply: false,
          loadComments: () => {},
          loadingComments: null,
        }}
        matchingRevision
        {...overrides}
      />
    </QueryClientProvider>
  );
  const result = render(element(props));
  return { onToggleCollapsed, rerender: (next: typeof props) => result.rerender(element(next)) };
}

class FakeHighlight {
  ranges: Range[];
  constructor(...ranges: Range[]) {
    this.ranges = ranges;
  }
}

const selectedOf = () => JSON.parse(screen.getByTestId("diff").dataset.selected!);

// The test setup's IntersectionObserver never fires, so sections stay unmounted
// unless something forces them.
describe("PullRequestFileSection overrides", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("mounts the diff when forced and keeps it mounted after the flag clears", () => {
    const { rerender } = renderSection();
    expect(screen.getByText("Loading diff…")).toBeInTheDocument();
    rerender({ forceMount: true });
    expect(screen.getByTestId("diff")).toBeInTheDocument();
    rerender({ forceMount: false });
    expect(screen.getByTestId("diff")).toBeInTheDocument();
  });

  it("bypasses the large-diff gate and keeps it ungated after the flag clears", () => {
    const { rerender } = renderSection({ forceMount: true }, LARGE_DIFF_THRESHOLD + 1);
    expect(screen.getByRole("button", { name: "Show diff" })).toBeInTheDocument();
    rerender({ forceMount: true, bypassLargeDiffGate: true });
    expect(screen.getByTestId("diff")).toBeInTheDocument();
    rerender({ forceMount: true, bypassLargeDiffGate: false });
    expect(screen.getByTestId("diff")).toBeInTheDocument();
  });

  it("renders a small diff inline however far apart its hunks are", () => {
    const hunks = [10, 2100, 4224].map(
      (line) =>
        `@@ -${line - 3},7 +${line - 3},7 @@\n` +
        [1, 2, 3].map((offset) => ` context ${line - 4 + offset}\n`).join("") +
        `-old ${line}\n+new ${line}\n` +
        [1, 2, 3].map((offset) => ` context ${line + offset}\n`).join(""),
    );
    const patch = `diff --git a/${FILE.path} b/${FILE.path}\n--- a/${FILE.path}\n+++ b/${FILE.path}\n${hunks.join("")}`;
    const [fileDiff] = parsePatchFiles(patch)[0].files;
    expect(fileDiff.hunks.reduce((rows, hunk) => rows + hunk.unifiedLineCount, 0)).toBe(24);

    renderSection({ forceMount: true, fileDiff });
    expect(screen.queryByText(/^Large diff/)).toBeNull();
    expect(screen.getByTestId("diff")).toBeInTheDocument();
  });

  it("shows a collapsed file while forced expanded", () => {
    const { rerender } = renderSection({ forceMount: true, collapsed: true });
    expect(screen.queryByTestId("diff")).toBeNull();
    rerender({ forceMount: true, collapsed: true, forceExpanded: true });
    expect(screen.getByRole("button", { name: /app\.ts/, expanded: true })).toBeInTheDocument();
    expect(screen.getByTestId("diff")).toBeInTheDocument();
  });

  it("keeps a sparse diff inline after its unchanged lines load", async () => {
    const { hydratePartialDiff } = await import("@pierre/diffs");
    const changedLines = [10, 1500];
    const fileText = (marker: string) =>
      Array.from({ length: 4300 }, (_, index) =>
        changedLines.includes(index + 1) ? `${marker} ${index + 1}\n` : `context ${index + 1}\n`,
      ).join("");
    const context = (from: number) =>
      [0, 1, 2].map((offset) => ` context ${from + offset}\n`).join("");
    const hunks = changedLines.map(
      (line) =>
        `@@ -${line - 3},7 +${line - 3},7 @@\n${context(line - 3)}` +
        `-old ${line}\n+new ${line}\n${context(line + 1)}`,
    );
    const patch = `diff --git a/${FILE.path} b/${FILE.path}\n--- a/${FILE.path}\n+++ b/${FILE.path}\n${hunks.join("")}`;
    const [fileDiff] = parsePatchFiles(patch)[0].files;
    const { rerender } = renderSection({ forceMount: true, fileDiff });
    expect(screen.getByTestId("diff")).toBeInTheDocument();

    // Expanding context hydrates the diff in place, so its file-level count grows to the whole file.
    hydratePartialDiff("merge", fileDiff, {
      oldFile: { name: FILE.path, contents: fileText("old") },
      newFile: { name: FILE.path, contents: fileText("new") },
    });
    expect(fileDiff.unifiedLineCount).toBeGreaterThan(LARGE_DIFF_THRESHOLD);
    rerender({ forceMount: true, fileDiff });
    expect(screen.queryByText(/^Large diff/)).toBeNull();
    expect(screen.getByTestId("diff")).toBeInTheDocument();
  });

  it("keeps the reader's committed selection through a find highlight", () => {
    const { rerender } = renderSection({ forceMount: true });
    fireEvent.click(screen.getByRole("button", { name: "Select lines" }));
    const selection = { start: 2, end: 3, side: "additions" };
    expect(selectedOf()).toEqual(selection);

    rerender({
      forceMount: true,
      highlight: { side: "deletions", line: 4, start: 6, end: 9 },
    });
    expect(selectedOf()).toEqual(selection);

    rerender({ forceMount: true, highlight: null });
    expect(selectedOf()).toEqual(selection);
  });

  it("paints the active match inside the diff's shadow root and centres its row", () => {
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
    const registry = new Map<string, FakeHighlight>();
    vi.stubGlobal("CSS", { highlights: registry });
    vi.stubGlobal("Highlight", FakeHighlight);
    const highlight = { side: "deletions" as const, line: 4, start: 6, end: 9 };
    const { rerender } = renderSection({ forceMount: true, highlight });

    const painted = registry.get("pr-find-active")!.ranges[0];
    expect(painted.toString()).toBe("old");
    expect(painted.startContainer.parentElement?.closest("[data-line]")).toHaveAttribute(
      "data-line-type",
      "change-deletion",
    );
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(scroll).toHaveBeenCalledWith({ block: "center" });

    // A re-render replaces the rows; the range is repainted on the new root without scrolling.
    rerender({ forceMount: true, highlight });
    const shadow = screen.getByTestId("diff").shadowRoot!;
    const repainted = registry.get("pr-find-active")!.ranges[0];
    expect(repainted.toString()).toBe("old");
    expect(repainted.startContainer.isConnected).toBe(true);
    expect(repainted.startContainer.getRootNode()).toBe(shadow);
    expect(scroll).toHaveBeenCalledTimes(1);

    rerender({ forceMount: true, highlight: null });
    expect(registry.has("pr-find-active")).toBe(false);
  });

  it("centres the row without the highlight API", () => {
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
    renderSection({
      forceMount: true,
      highlight: { side: "additions", line: 4, start: 0, end: 3 },
    });
    expect(scroll).toHaveBeenCalledWith({ block: "center" });
  });

  it("renders header actions outside the collapse toggle", () => {
    const onAction = vi.fn();
    const { onToggleCollapsed } = renderSection({
      headerActions: (
        <button type="button" onClick={onAction}>
          Copy path
        </button>
      ),
    });
    fireEvent.click(screen.getByRole("button", { name: "Copy path" }));
    expect(onAction).toHaveBeenCalledOnce();
    expect(onToggleCollapsed).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /app\.ts/ })).not.toContainElement(
      screen.getByRole("button", { name: "Copy path" }),
    );
  });

  it("shows no review features while review is off, and keeps the file's own actions", () => {
    const threads = [THREAD];
    renderSection({
      reviewable: false,
      forceMount: true,
      threads,
      headerActions: <button type="button">Copy path</button>,
      reviewActions: <button type="button">Viewed control</button>,
    });

    expect(screen.getByTestId("diff")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy path" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Viewed control" })).toBeNull();
    expect(screen.queryByTitle("1 conversation")).toBeNull();
    expect(screen.queryByRole("region", { name: "New review conversation" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Select lines" }));
    expect(selectedOf()).toBeNull();
  });

  it("shows the review actions and the thread's conversation count while review is on", () => {
    renderSection({
      forceMount: true,
      threads: [THREAD],
      reviewActions: <button type="button">Viewed control</button>,
    });

    expect(screen.getByRole("button", { name: "Viewed control" })).toBeInTheDocument();
    expect(screen.getByTitle("1 conversation")).toBeInTheDocument();
  });

  it("keeps the diff's annotations when a parent re-renders with the same conversations", () => {
    renderedAnnotations.length = 0;
    const { rerender } = renderSection({ forceMount: true, threads: [THREAD], localComments: [] });
    rerender({ forceMount: true, threads: [THREAD], localComments: [] });
    expect(renderedAnnotations.length).toBeGreaterThan(1);
    expect(new Set(renderedAnnotations).size).toBe(1);
  });
});
