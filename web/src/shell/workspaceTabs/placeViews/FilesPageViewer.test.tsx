import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { type ComponentProps, type ReactNode, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Comment } from "@/hooks/useComments";
import { getSeenCommentIds } from "@/hooks/useSeenComments";
import type { useComparisonFileDiff } from "@/hooks/useComparisonFileDiff";
import {
  downloadWorkspaceFile,
  type FileContentResponse,
  useFileContent,
} from "@/hooks/useFileContent";
import type { CodeMirrorFileEditor } from "@/shell/codeMirror/CodeMirrorFileEditor";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { readFileViewPreferences, writeStickyScroll } from "@/lib/fileViewPreferences";
import { LEVEL_COMMENT, LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import type { FileViewer } from "@/shell/FileViewer";
import { useChatStore } from "@/store/chatStore";
import { useFileFinderStore } from "@/store/fileFinder";

import { type FilesPageLeaveGuard, FilesPageViewer } from "./FilesPageViewer";

const captured = vi.hoisted(() => ({
  editor: null as ComponentProps<typeof CodeMirrorFileEditor> | null,
  viewer: null as ComponentProps<typeof FileViewer> | null,
}));
const sandboxResume = vi.hoisted(() => ({
  view: {
    status: "none" as "none" | "asleep" | "resuming" | "failed",
    failure: null as string | null,
    availability: { available: false } as { available: boolean; reason?: string },
    resume: vi.fn(),
  },
}));

vi.mock("@/hooks/useFileContent", () => ({
  useFileContent: vi.fn(),
  downloadWorkspaceFile: vi.fn(),
}));
vi.mock("@/hooks/useSandboxResume", () => ({
  useSandboxResume: () => sandboxResume.view,
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
const sessionComments = vi.hoisted(() => ({
  data: undefined as Comment[] | undefined,
  failed: false,
}));
const commentMutations = vi.hoisted(() => ({ add: vi.fn() }));
vi.mock("@/hooks/useComments", () => ({
  useComments: (_sessionId: string, path?: string) => ({
    data: sessionComments.data?.filter((comment) => comment.path === path),
    isPending: sessionComments.data === undefined && !sessionComments.failed,
  }),
  useAddComment: () => ({ mutateAsync: commentMutations.add }),
  useUpdateComment: () => ({ mutate: vi.fn() }),
  useDeleteComment: () => ({ mutate: vi.fn() }),
  useSendCommentsToAgent: () => ({ mutate: vi.fn(), isPending: false }),
}));
const comparison = vi.hoisted(() => ({
  diff: { base: "head" } as ReturnType<typeof useComparisonFileDiff>,
  useDiff: vi.fn(),
}));
vi.mock("@/hooks/useComparisonFileDiff", () => ({
  useComparisonFileDiff: (...args: unknown[]) => {
    comparison.useDiff(...args);
    return comparison.diff;
  },
}));
vi.mock("@/shell/codeMirror/CodeMirrorFileEditor", () => ({
  CodeMirrorFileEditor: (props: ComponentProps<typeof CodeMirrorFileEditor>) => {
    captured.editor = props;
    // As the real find bar does, an opened find takes focus.
    return (
      <div data-testid="editor">
        {props.content}
        {props.searchOpen ? (
          <input aria-label="Find" data-testid="file-find-input" autoFocus />
        ) : null}
      </div>
    );
  },
}));
vi.mock("@/shell/FileViewer", () => ({
  FileViewer: (props: ComponentProps<typeof FileViewer>) => {
    captured.viewer = props;
    return <div data-testid="file-viewer">{props.path}</div>;
  },
}));

type FileResult = ReturnType<typeof useFileContent>;

/** The file's actions read the session's hosts, so the page needs a query client. */
function Providers({ children }: { children: ReactNode }) {
  const [client] = useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return (
    <QueryClientProvider client={client}>
      <TooltipProvider>{children}</TooltipProvider>
    </QueryClientProvider>
  );
}

function file(path: string, content: string, extra: Partial<FileContentResponse> = {}) {
  return {
    object: "session.environment.filesystem.file_content",
    path,
    content_type: null,
    encoding: "utf-8",
    content,
    bytes: content.length,
    ...extra,
  } satisfies FileContentResponse;
}

function renderViewer(
  path: string,
  result: Partial<FileResult>,
  props: Partial<ComponentProps<typeof FilesPageViewer>> = {},
) {
  vi.mocked(useFileContent).mockReturnValue({ isFetching: false, ...result } as FileResult);
  const onClose = vi.fn();
  const view = render(
    <FilesPageViewer conversationId="conv_1" path={path} active onClose={onClose} {...props} />,
    { wrapper: Providers },
  );
  return { onClose, ...view };
}

beforeEach(() => {
  captured.editor = null;
  captured.viewer = null;
  sessionComments.data = [];
  sessionComments.failed = false;
  sandboxResume.view.status = "none";
  sandboxResume.view.failure = null;
  sandboxResume.view.availability = { available: false };
  sandboxResume.view.resume.mockReset();
  comparison.useDiff.mockClear();
  vi.mocked(useFileContent).mockReset();
});
afterEach(() => {
  cleanup();
  // The finder store is app-wide; reset it even when a test fails part-way.
  useFileFinderStore.getState().setAvailableSession(null);
  useFileFinderStore.setState({ request: null });
});

describe("FilesPageViewer", () => {
  it.each(["charts/sales.vl.json", "charts/sales.vega-lite.json"])(
    "routes %s to the chart-capable viewer only while charts are on",
    (path) => {
      const content = '{"mark":"bar","data":{"values":[]}}';
      vi.mocked(useFileContent).mockReturnValue({
        isFetching: false,
        data: file(path, content),
      } as FileResult);
      const chartViewer = (enabled: boolean) => (
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, features: { vega_lite_charts: enabled } }}
        >
          <FilesPageViewer conversationId="conv_1" path={path} active onClose={() => {}} />
        </CapabilitiesProvider>
      );
      const { rerender } = render(chartViewer(false), { wrapper: Providers });
      expect(screen.getByTestId("editor")).toHaveTextContent(content);
      expect(screen.queryByTestId("file-viewer")).toBeNull();

      rerender(chartViewer(true));
      expect(screen.getByTestId("file-viewer")).toHaveTextContent(path);
      expect(screen.queryByTestId("editor")).toBeNull();

      rerender(chartViewer(false));
      expect(screen.getByTestId("editor")).toHaveTextContent(content);
      expect(screen.queryByTestId("file-viewer")).toBeNull();
    },
  );

  it("gives the app's viewer the diff under the session's comparison, and leaves the text editor out of it", () => {
    const diff = { base: "comparison", changed: true, deleted: false, query: {} } as ReturnType<
      typeof useComparisonFileDiff
    >;
    comparison.diff = diff;
    renderViewer("README.md", { data: file("README.md", "# Title") });
    expect(captured.viewer?.comparisonDiff).toBe(diff);
    expect(comparison.useDiff).toHaveBeenCalledWith("conv_1", "README.md");
    cleanup();
    comparison.useDiff.mockClear();
    renderViewer("src/app.ts", { data: file("src/app.ts", "code") });
    expect(comparison.useDiff).not.toHaveBeenCalled();
    comparison.diff = { base: "head" };
  });

  it("reads the file only while its tab is on screen", () => {
    renderViewer("a.ts", { data: file("a.ts", "x") }, { active: false });
    expect(useFileContent).toHaveBeenCalledWith("conv_1", "a.ts", { visible: false });
  });

  it("shows resume progress and retry instead of spinning while the sandbox is stopped", () => {
    sandboxResume.view.status = "resuming";
    renderViewer("artifacts/report.md", {});
    expect(screen.getByRole("status")).toHaveTextContent("Resuming sandbox…");
    expect(screen.queryByLabelText("Loading artifacts/report.md")).toBeNull();

    cleanup();
    sandboxResume.view.status = "failed";
    sandboxResume.view.failure = "The sandbox didn't come online.";
    sandboxResume.view.availability = { available: true };
    renderViewer("artifacts/report.md", {});
    expect(screen.getByRole("alert")).toHaveTextContent("The sandbox didn't come online.");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(sandboxResume.view.resume).toHaveBeenCalledOnce();
  });

  it("edits text in CodeMirror at the cited position, with Show changes and no Close in its toolbar", async () => {
    const onShowChanges = vi.fn();
    const position = { line: 3 };
    renderViewer(
      "src/a.ts",
      { data: file("src/a.ts", "const a = 1;", { truncated: true }) },
      { onShowChanges, position },
    );
    expect(screen.getByTestId("editor")).toHaveTextContent("const a = 1;");
    expect(captured.editor).toMatchObject({ path: "src/a.ts", truncated: true, position });
    await userEvent.click(screen.getByRole("button", { name: "Show changes" }));
    expect(onShowChanges).toHaveBeenCalledTimes(1);
    // The tab's own close button closes the file, so the toolbar has no Close.
    expect(screen.queryByRole("button", { name: "Close file" })).toBeNull();
  });

  it("ends a text file's toolbar with the tree's toggle, after the file's actions", () => {
    renderViewer(
      "src/a.ts",
      { data: file("src/a.ts", "const a = 1;") },
      { toolbarTrailing: <button type="button">Hide tree</button>, onShowChanges: vi.fn() },
    );
    const toggle = screen.getByRole("button", { name: "Hide tree" });
    const toolbar = toggle.parentElement!;
    expect(toolbar.lastElementChild).toBe(toggle);
    const actions = within(toolbar).getByRole("button", { name: "File actions" });
    expect(actions.compareDocumentPosition(toggle) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("offers no Show changes button where the file has no changes view", () => {
    renderViewer("a.ts", { data: file("a.ts", "x") });
    expect(screen.queryByRole("button", { name: "Show changes" })).toBeNull();
  });

  it("puts find, the file's paths, its download and view settings, and the finders in File actions", async () => {
    useFileFinderStore.getState().setAvailableSession("conv_1", { textSearch: true });
    renderViewer("src/a.ts", { data: file("src/a.ts", "x") });
    await userEvent.click(screen.getByRole("button", { name: "File actions" }));
    const menu = screen.getByRole("menu");
    const rows = [...menu.querySelectorAll('[role^="menuitem"]')].map((row) => row.textContent);
    // Without a host, the file has no editor or file manager to open it in.
    expect(rows).toEqual([
      "Find in file",
      "Copy path",
      "Copy link to file",
      "Download file",
      "Sticky scroll",
      "Go to file in workspace…",
      "Search text in workspace…",
    ]);
    expect(captured.editor!.searchOpen).toBe(false);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Find in file" }));
    expect(captured.editor!.searchOpen).toBe(true);
    // The closing menu leaves focus in the find field rather than taking it back to ⋯.
    await waitFor(() => expect(screen.getByTestId("file-find-input")).toHaveFocus());
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 20);
        }),
    );
    expect(screen.getByTestId("file-find-input")).toHaveFocus();
    // Asked again while find is still open, it asks the editor to refocus the find field.
    const firstRequest = captured.editor!.searchFocusNonce;
    await userEvent.click(screen.getByRole("button", { name: "File actions" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Find in file" }));
    expect(captured.editor!.searchOpen).toBe(true);
    expect(captured.editor!.searchFocusNonce).not.toBe(firstRequest);
    act(() => captured.editor!.onSearchHandled!());
    expect(captured.editor!.searchOpen).toBe(false);
  });

  it("turns sticky scroll off and on from File actions, keeping the menu open", async () => {
    writeStickyScroll(true);
    renderViewer("src/a.ts", { data: file("src/a.ts", "x") });
    await userEvent.click(screen.getByRole("button", { name: "File actions" }));
    const row = screen.getByRole("menuitemcheckbox", { name: "Sticky scroll" });
    expect(row).toHaveAttribute("aria-checked", "true");
    await userEvent.click(row);
    expect(readFileViewPreferences().stickyScroll).toBe(false);
    expect(screen.getByRole("menuitemcheckbox", { name: "Sticky scroll" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(captured.editor!.stickyScroll).toBe(false);
    await userEvent.click(screen.getByRole("menuitemcheckbox", { name: "Sticky scroll" }));
    expect(readFileViewPreferences().stickyScroll).toBe(true);
  });

  it.each([
    ["downloads the file for its own session", () => Promise.resolve(), false],
    ["says so when the download fails", () => Promise.reject(new Error("offline")), true],
  ])("File actions' Download file %s", async (_case, download, fails) => {
    vi.mocked(downloadWorkspaceFile).mockReset().mockImplementation(download);
    vi.mocked(toast.error).mockClear();
    renderViewer("src/a.ts", { data: file("src/a.ts", "x") });
    await userEvent.click(screen.getByRole("button", { name: "File actions" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Download file" }));
    expect(downloadWorkspaceFile).toHaveBeenCalledExactlyOnceWith("conv_1", "src/a.ts");
    if (fails) await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Download failed"));
    else {
      await act(() => Promise.resolve());
      expect(toast.error).not.toHaveBeenCalled();
    }
  });

  it("leaves the finders out of File actions while the session can't search", async () => {
    renderViewer("src/a.ts", { data: file("src/a.ts", "x") });
    await userEvent.click(screen.getByRole("button", { name: "File actions" }));
    expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Go to file in workspace…" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Search text in workspace…" })).toBeNull();
  });

  it("offers Go to File but not Search Text where the session's files can't be searched for text", async () => {
    useFileFinderStore.getState().setAvailableSession("conv_1");
    renderViewer("src/a.ts", { data: file("src/a.ts", "x") });
    await userEvent.click(screen.getByRole("button", { name: "File actions" }));
    expect(screen.getByRole("menuitem", { name: "Go to file in workspace…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Search text in workspace…" })).toBeNull();
  });

  it("opens a finder from File actions only once focus is back on ⋯", async () => {
    useFileFinderStore.getState().setAvailableSession("conv_1", { textSearch: true });
    renderViewer("src/a.ts", { data: file("src/a.ts", "x") });
    const trigger = screen.getByRole("button", { name: "File actions" });
    const openFromMenu = async (row: string, kind: "files" | "text") => {
      useFileFinderStore.setState({ request: null });
      let focusedOnRequest: Element | null = null;
      const stop = useFileFinderStore.subscribe((state) => {
        if (state.request && !focusedOnRequest) focusedOnRequest = document.activeElement;
      });
      await userEvent.click(trigger);
      await userEvent.click(screen.getByRole("menuitem", { name: row }));
      await waitFor(() => expect(useFileFinderStore.getState().request).toMatchObject({ kind }));
      stop();
      expect(focusedOnRequest).toBe(trigger);
    };
    await openFromMenu("Go to file in workspace…", "files");
    await openFromMenu("Search text in workspace…", "text");
  });

  it("shows the editor's save status in the toolbar", () => {
    renderViewer("a.ts", { data: file("a.ts", "x") });
    expect(screen.queryByText("Saving…")).toBeNull();
    act(() => captured.editor!.onSaveStatusChange!("saving"));
    expect(screen.getByText("Saving…")).toBeInTheDocument();
    act(() => captured.editor!.onSaveStatusChange!("error"));
    expect(screen.getByText("Save failed")).toBeInTheDocument();
  });

  it("shows an image in the app's viewer, and text-named bytes that aren't text there too", () => {
    renderViewer("logo.png", { data: file("logo.png", "", { content_type: "image/png" }) });
    expect(screen.getByTestId("file-viewer")).toHaveTextContent("logo.png");
    expect(screen.queryByTestId("editor")).toBeNull();
    cleanup();
    renderViewer("data.txt", {
      data: file("data.txt", btoa("\xff\xfe\xfd"), { encoding: "base64" }),
    });
    expect(screen.getByTestId("file-viewer")).toHaveTextContent("data.txt");
    expect(screen.queryByTestId("editor")).toBeNull();
  });

  it.each([
    ["site/index.html", "<h1>Hi</h1>"],
    ["analysis.ipynb", '{"cells":[]}'],
    ["data/rows.csv", "a,b\n1,2"],
  ])(
    "opens %s, which is text, in the app's preview with the tab's leave question",
    (path, content) => {
      const registerLeaveGuard = vi.fn(() => () => {});
      renderViewer(path, { data: file(path, content) }, { registerLeaveGuard });
      expect(screen.getByTestId("file-viewer")).toHaveTextContent(path);
      expect(screen.queryByTestId("editor")).toBeNull();
      expect(captured.viewer).toMatchObject({ path, registerLeaveGuard });
    },
  );

  it("opens Markdown in the app's rich preview, which asks the tab's leave question for its edits", () => {
    const registerLeaveGuard = vi.fn(() => () => {});
    const position = { line: 4 };
    const { onClose } = renderViewer(
      "docs/guide.md",
      { data: file("docs/guide.md", "# Guide") },
      { registerLeaveGuard, position },
    );
    expect(screen.getByTestId("file-viewer")).toHaveTextContent("docs/guide.md");
    expect(screen.queryByTestId("editor")).toBeNull();
    expect(captured.viewer).toMatchObject({
      conversationId: "conv_1",
      path: "docs/guide.md",
      position,
      open: true,
      frameless: true,
      registerLeaveGuard,
    });
    captured.viewer!.onClose();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("marks a text file's open comments in the editor, and opens a mark's thread on a click", () => {
    const comment = (id: string, extra: Partial<Comment>): Comment => ({
      id,
      conversation_id: "conv_1",
      path: "src/app.ts",
      start_index: 6,
      end_index: 7,
      body: "Rename",
      status: "draft",
      created_at: 1,
      updated_at: 1,
      anchor_content: "a",
      created_by: null,
      ...extra,
    });
    sessionComments.data = [
      comment("open", {}),
      comment("addressed", { status: "addressed" }),
      comment("review", {
        anchor_metadata: {
          pr_url: "https://github.example.com/o/r/pull/1",
          side: "RIGHT",
          line: 1,
          start_line: null,
          head_sha: "abc",
          base_sha: "def",
        },
      }),
      comment("other", { path: "src/other.ts" }),
    ];
    const onOpenComment = vi.fn();
    renderViewer("src/app.ts", { data: file("src/app.ts", "const a = 1;\n") }, { onOpenComment });

    const options = captured.editor!.commentOptions!;
    expect(options.comments.map((each) => each.id)).toEqual(["open"]);
    // The editor reports a click on a mark as the comment's range, without its ID.
    act(() => options.onSetActiveSelection({ start_index: 6, end_index: 7, anchor_content: "a" }));
    expect(onOpenComment).toHaveBeenCalledWith("open");
    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });

  it("starts a comment on a new selection beside the editor, and posts it", async () => {
    vi.mocked(toast.error).mockClear();
    commentMutations.add.mockReset();
    commentMutations.add.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({});
    renderViewer("src/app.ts", { data: file("src/app.ts", "const a = 1;\n") });
    const editor = screen.getByTestId("editor");
    expect(captured.editor!.commentOptions!.canComment).toBe(true);
    const selection = { start_index: 0, end_index: 5, anchor_content: "const" };
    act(() => captured.editor!.commentOptions!.onSetActiveSelection(selection));
    // The comment box opens beside the same editor, on the selection.
    expect(screen.getByTestId("editor")).toBe(editor);
    expect(captured.editor!.commentOptions!.activeSelection).toEqual(selection);
    const panel = screen.getByTestId("comments-panel");
    expect(within(panel).getByText("const")).toBeInTheDocument();
    await userEvent.type(within(panel).getByPlaceholderText("Add a comment…"), "Rename it");
    await userEvent.click(within(panel).getByRole("button", { name: "Add Comment" }));
    expect(commentMutations.add).toHaveBeenCalledWith({
      path: "src/app.ts",
      body: "Rename it",
      ...selection,
    });
    // A failed save keeps the text and the selection, to try again.
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/Couldn't add/)),
    );
    expect(within(panel).getByPlaceholderText("Add a comment…")).toHaveValue("Rename it");
    expect(captured.editor!.commentOptions!.activeSelection).toEqual(selection);
    await userEvent.click(within(panel).getByRole("button", { name: "Add Comment" }));
    await waitFor(() => expect(captured.editor!.commentOptions!.activeSelection).toBeNull());
    expect(screen.getByTestId("editor")).toBe(editor);
  });

  it("keeps a comment being typed through mark and list clicks, a new selection and hiding", async () => {
    sessionComments.data = [
      {
        id: "open",
        conversation_id: "conv_1",
        path: "src/app.ts",
        start_index: 6,
        end_index: 7,
        body: "Rename",
        status: "draft",
        created_at: 1,
        updated_at: 1,
        anchor_content: "a",
        created_by: null,
      },
    ];
    const onOpenComment = vi.fn();
    renderViewer("src/app.ts", { data: file("src/app.ts", "const a = 1;\n") }, { onOpenComment });
    act(() =>
      captured.editor!.commentOptions!.onSetActiveSelection({
        start_index: 0,
        end_index: 5,
        anchor_content: "const",
      }),
    );
    await userEvent.type(screen.getByPlaceholderText("Add a comment…"), "Draft");
    act(() =>
      captured.editor!.commentOptions!.onSetActiveSelection({
        start_index: 6,
        end_index: 7,
        anchor_content: "a",
      }),
    );
    await userEvent.click(within(screen.getByTestId("comments-panel")).getByText("Rename"));
    act(() =>
      captured.editor!.commentOptions!.onSetActiveSelection({
        start_index: 8,
        end_index: 9,
        anchor_content: "=",
      }),
    );
    expect(onOpenComment).not.toHaveBeenCalled();
    expect(captured.editor!.commentOptions!.activeSelection?.anchor_content).toBe("const");
    // Hidden, the draft stays; a click that would drop it shows it again.
    await userEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    expect(screen.getByTestId("comments-panel")).not.toBeVisible();
    act(() =>
      captured.editor!.commentOptions!.onSetActiveSelection({
        start_index: 6,
        end_index: 7,
        anchor_content: "a",
      }),
    );
    expect(onOpenComment).not.toHaveBeenCalled();
    expect(screen.getByTestId("comments-panel")).toBeVisible();
    expect(screen.getByPlaceholderText("Add a comment…")).toHaveValue("Draft");
  });

  it("keeps a comment being typed when the file changes outside, and its highlight on its words", async () => {
    const { rerender, onClose } = renderViewer("src/app.ts", {
      data: file("src/app.ts", "const a = 1;\n"),
    });
    const selection = { start_index: 0, end_index: 5, anchor_content: "const" };
    act(() => captured.editor!.commentOptions!.onSetActiveSelection(selection));
    const box = screen.getByPlaceholderText("Add a comment…");
    await userEvent.type(box, "Draft");
    const outsideWrite = (text: string) => {
      vi.mocked(useFileContent).mockReturnValue({
        isFetching: false,
        data: file("src/app.ts", text),
      } as FileResult);
      rerender(
        <FilesPageViewer conversationId="conv_1" path="src/app.ts" active onClose={onClose} />,
      );
    };
    outsideWrite("// x\nconst a = 1;\n");
    expect(box).toHaveValue("Draft");
    const moved = { start_index: 5, end_index: 10, anchor_content: "const" };
    expect(captured.editor!.commentOptions!.activeSelection).toEqual(moved);
    // It's posted where its words are now.
    commentMutations.add.mockReset();
    commentMutations.add.mockRejectedValueOnce(new Error("offline"));
    await userEvent.click(screen.getByRole("button", { name: "Add Comment" }));
    expect(commentMutations.add).toHaveBeenCalledWith({
      path: "src/app.ts",
      body: "Draft",
      ...moved,
    });
    // With its words gone, nothing is highlighted, and posting is refused but keeps the text.
    vi.mocked(toast.error).mockClear();
    outsideWrite("let a = 1;\n");
    expect(captured.editor!.commentOptions!.activeSelection).toBeNull();
    await waitFor(() => expect(box).toHaveValue("Draft"));
    await userEvent.click(screen.getByRole("button", { name: "Add Comment" }));
    expect(commentMutations.add).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/selected text has changed/));
    expect(box).toHaveValue("Draft");
  });

  it("marks the comments read while they're on screen in a shown tab", async () => {
    sessionComments.data = [
      {
        id: "seen-here",
        conversation_id: "conv_1",
        path: "src/app.ts",
        start_index: 6,
        end_index: 7,
        body: "Rename",
        status: "draft",
        created_at: 1,
        updated_at: 1,
        anchor_content: "a",
        created_by: null,
      },
    ];
    const { rerender, onClose } = renderViewer("src/app.ts", {
      data: file("src/app.ts", "const a = 1;\n"),
    });
    const tab = (active: boolean) => (
      <FilesPageViewer
        conversationId="conv_1"
        path="src/app.ts"
        active={active}
        onClose={onClose}
      />
    );
    rerender(tab(false));
    await userEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(getSeenCommentIds().has("seen-here")).toBe(false);
    rerender(tab(true));
    expect(getSeenCommentIds().has("seen-here")).toBe(true);
  });

  it("opens an open comment's thread from its card, but leaves a sent one in the list", async () => {
    const comment = (id: string, status: Comment["status"], body: string): Comment => ({
      id,
      conversation_id: "conv_1",
      path: "src/app.ts",
      start_index: 6,
      end_index: 7,
      body,
      status,
      created_at: 1,
      updated_at: 1,
      anchor_content: "a",
      created_by: null,
    });
    sessionComments.data = [
      comment("open", "draft", "Rename"),
      comment("sent", "addressed", "Done"),
    ];
    const onOpenComment = vi.fn();
    renderViewer("src/app.ts", { data: file("src/app.ts", "const a = 1;\n") }, { onOpenComment });
    await userEvent.click(screen.getByRole("button", { name: "Show comments" }));
    const panel = screen.getByTestId("comments-panel");
    await userEvent.click(within(panel).getByRole("button", { name: /^Sent/ }));
    await userEvent.click(within(panel).getByText("Done"));
    expect(onOpenComment).not.toHaveBeenCalled();
    expect(screen.getByTestId("editor")).toBeInTheDocument();
    await userEvent.click(within(panel).getByRole("button", { name: /^Open/ }));
    await userEvent.click(within(panel).getByText("Rename"));
    expect(onOpenComment).toHaveBeenCalledWith("open");
  });

  it("toggles the file's comments beside the editor from the toolbar", async () => {
    renderViewer("src/app.ts", { data: file("src/app.ts", "const a = 1;\n") });
    const editor = screen.getByTestId("editor");
    await userEvent.click(screen.getByRole("button", { name: "Show comments" }));
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Hide comments" }));
    expect(screen.getByTestId("comments-panel")).not.toBeVisible();
    expect(screen.getByTestId("editor")).toBe(editor);
  });

  it("starts a comment on another view's selection once, after the file settles", () => {
    vi.mocked(toast.error).mockClear();
    const request = {
      id: "review",
      path: "src/app.ts",
      start_index: 0,
      end_index: 5,
      anchor_content: "const",
      text: "const a = 1;\n",
      madeAt: 0,
    };
    const { rerender, onClose, unmount } = renderViewer(
      "src/app.ts",
      { data: file("src/app.ts", request.text), isFetching: true },
      { commentSelection: request },
    );
    expect(screen.queryByTestId("comments-panel")).toBeNull();
    // Unsaved edits hold it too, until they save.
    act(() => captured.editor!.onDirtyChange!(true));
    vi.mocked(useFileContent).mockReturnValue({
      isFetching: false,
      data: file("src/app.ts", "// header\nconst a = 1;\n"),
    } as FileResult);
    const page = (
      <FilesPageViewer
        conversationId="conv_1"
        path="src/app.ts"
        active
        onClose={onClose}
        commentSelection={request}
      />
    );
    rerender(page);
    expect(screen.queryByTestId("comments-panel")).toBeNull();
    act(() => captured.editor!.onDirtyChange!(false));
    // Taken against the settled text, where the selected words moved down a line.
    expect(captured.editor!.commentOptions!.activeSelection).toEqual({
      start_index: 10,
      end_index: 15,
      anchor_content: "const",
    });
    expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
    unmount();
    // Shown again, as after switching tabs, the file doesn't take the same request twice.
    render(page, { wrapper: Providers });
    expect(captured.editor!.commentOptions!.activeSelection).toBeNull();
    expect(screen.queryByTestId("comments-panel")).toBeNull();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("opens the thread of a comment a handed selection covers, once the comments load", () => {
    const onOpenComment = vi.fn();
    const request = {
      id: "on-open",
      path: "src/app.ts",
      start_index: 6,
      end_index: 7,
      anchor_content: "a",
      text: "const a = 1;\n",
      madeAt: 0,
    };
    sessionComments.data = undefined;
    const { rerender, onClose } = renderViewer(
      "src/app.ts",
      { data: file("src/app.ts", request.text) },
      { commentSelection: request, onOpenComment },
    );
    expect(onOpenComment).not.toHaveBeenCalled();
    sessionComments.data = [
      {
        id: "open",
        conversation_id: "conv_1",
        path: "src/app.ts",
        start_index: 6,
        end_index: 7,
        body: "Rename",
        status: "draft",
        created_at: 1,
        updated_at: 1,
        anchor_content: "a",
        created_by: null,
      },
    ];
    rerender(
      <FilesPageViewer
        conversationId="conv_1"
        path="src/app.ts"
        active
        onClose={onClose}
        commentSelection={request}
        onOpenComment={onOpenComment}
      />,
    );
    expect(onOpenComment).toHaveBeenCalledWith("open");
    expect(captured.editor!.lockedReason).toBeUndefined();
  });

  it("still starts a handed comment when the file's comments fail to load", () => {
    sessionComments.data = undefined;
    sessionComments.failed = true;
    renderViewer(
      "src/app.ts",
      { data: file("src/app.ts", "const a = 1;\n") },
      {
        commentSelection: {
          id: "no-comments",
          path: "src/app.ts",
          start_index: 0,
          end_index: 5,
          anchor_content: "const",
          text: "const a = 1;\n",
          madeAt: 0,
        },
      },
    );
    expect(captured.editor!.commentOptions!.activeSelection?.anchor_content).toBe("const");
    expect(screen.getByPlaceholderText("Add a comment…")).toBeInTheDocument();
  });

  it("doesn't start a handed comment for a reader", () => {
    renderViewer(
      "src/app.ts",
      { data: file("src/app.ts", "const a = 1;\n") },
      {
        permissionLevel: 1,
        commentSelection: {
          id: "reader",
          path: "src/app.ts",
          start_index: 0,
          end_index: 5,
          anchor_content: "const",
          text: "const a = 1;\n",
          madeAt: 0,
        },
      },
    );
    expect(captured.editor!.commentOptions!.activeSelection).toBeNull();
    expect(screen.queryByTestId("comments-panel")).toBeNull();
  });

  it("starts a handed comment for a commenter, who can't edit", () => {
    renderViewer(
      "src/app.ts",
      { data: file("src/app.ts", "const a = 1;\n") },
      {
        permissionLevel: LEVEL_COMMENT,
        commentSelection: {
          id: "commenter",
          path: "src/app.ts",
          start_index: 0,
          end_index: 5,
          anchor_content: "const",
          text: "const a = 1;\n",
          madeAt: 0,
        },
      },
    );
    expect(captured.editor!.commentOptions!.canComment).toBe(true);
    expect(captured.editor!.commentOptions!.activeSelection?.anchor_content).toBe("const");
    expect(screen.getByPlaceholderText("Add a comment…")).toBeInTheDocument();
  });

  it("lets a commenter comment beside the editor, but leaves Address All to editors", async () => {
    useChatStore.setState({ boundAgentId: "agent_1" });
    sessionComments.data = [
      {
        id: "draft",
        conversation_id: "conv_1",
        path: "src/app.ts",
        start_index: 6,
        end_index: 7,
        body: "Rename",
        status: "draft",
        created_at: 1,
        updated_at: 1,
        anchor_content: "a",
        created_by: null,
      },
    ];
    const showComments = async (permissionLevel: number) => {
      renderViewer(
        "src/app.ts",
        { data: file("src/app.ts", "const a = 1;\n") },
        { permissionLevel },
      );
      await userEvent.click(screen.getByRole("button", { name: "Show comments" }));
      return screen.getByTestId("comments-panel");
    };
    try {
      const commenter = await showComments(LEVEL_COMMENT);
      expect(captured.editor!.commentOptions!.canComment).toBe(true);
      // Nor may a commenter attach a selection to the agent.
      expect(captured.editor!.commentOptions!.canMessageAgent).toBe(false);
      expect(within(commenter).getByRole("button", { name: /Address All/ })).toBeDisabled();
      act(() =>
        captured.editor!.commentOptions!.onSetActiveSelection({
          start_index: 0,
          end_index: 5,
          anchor_content: "const",
        }),
      );
      expect(within(commenter).getByPlaceholderText("Add a comment…")).toBeInTheDocument();
      cleanup();

      const editor = await showComments(LEVEL_EDIT);
      expect(within(editor).getByRole("button", { name: /Address All/ })).toBeEnabled();
      expect(captured.editor!.commentOptions!.canMessageAgent).toBe(true);
      cleanup();

      await showComments(LEVEL_READ);
      expect(captured.editor!.commentOptions!.canComment).toBe(false);
      expect(captured.editor!.commentOptions!.canMessageAgent).toBe(false);
    } finally {
      useChatStore.setState({ boundAgentId: null });
    }
  });

  it("keeps the editor as it is and reports a handed selection whose text has moved", () => {
    vi.mocked(toast.error).mockClear();
    renderViewer(
      "src/app.ts",
      { data: file("src/app.ts", "let a = 1;\n") },
      {
        commentSelection: {
          id: "moved",
          path: "src/app.ts",
          start_index: 0,
          end_index: 5,
          anchor_content: "const",
          text: "const a = 1;\n",
          madeAt: 0,
        },
      },
    );
    expect(captured.editor!.commentOptions!.activeSelection).toBeNull();
    expect(screen.queryByTestId("comments-panel")).toBeNull();
    expect(toast.error).toHaveBeenCalledTimes(1);
  });

  it("drops the marks and ignores a click on one while the file has unsaved edits", () => {
    sessionComments.data = [
      {
        id: "open",
        conversation_id: "conv_1",
        path: "src/app.ts",
        start_index: 6,
        end_index: 7,
        body: "Rename",
        status: "draft",
        created_at: 1,
        updated_at: 1,
        anchor_content: "a",
        created_by: null,
      },
    ];
    const onOpenComment = vi.fn();
    renderViewer("src/app.ts", { data: file("src/app.ts", "const a = 1;\n") }, { onOpenComment });
    act(() => captured.editor!.onDirtyChange!(true));
    const options = captured.editor!.commentOptions!;
    expect(options.comments).toEqual([]);
    act(() => options.onSetActiveSelection({ start_index: 6, end_index: 7, anchor_content: "a" }));
    expect(onOpenComment).not.toHaveBeenCalled();
  });

  it("shows a text file at a linked comment's thread in the app's viewer, afresh for each comment", () => {
    const text = { data: file("src/app.ts", "const a = 1;\n") };
    const { rerender, onClose } = renderViewer("src/app.ts", text, { commentId: "c1" });
    // The editor has no threads, so the app's viewer shows the file at the comment.
    expect(screen.queryByTestId("editor")).toBeNull();
    expect(captured.viewer!.linkedCommentId).toBe("c1");
    const viewerFor = (commentId: string) => (
      <FilesPageViewer
        conversationId="conv_1"
        path="src/app.ts"
        active
        onClose={onClose}
        commentId={commentId}
      />
    );
    const first = screen.getByTestId("file-viewer");
    rerender(viewerFor("c1"));
    expect(screen.getByTestId("file-viewer")).toBe(first);
    rerender(viewerFor("c2"));
    expect(screen.getByTestId("file-viewer")).not.toBe(first);
    expect(captured.viewer!.linkedCommentId).toBe("c2");
  });

  it("gives the app's viewer the session's permission level, for rich files and bytes that aren't text", () => {
    renderViewer(
      "docs/guide.md",
      { data: file("docs/guide.md", "# Guide") },
      { permissionLevel: 1 },
    );
    expect(captured.viewer!.permissionLevel).toBe(1);
    cleanup();
    captured.viewer = null;
    renderViewer(
      "data.txt",
      { data: file("data.txt", btoa("\xff\xfe\xfd"), { encoding: "base64" }) },
      { permissionLevel: 1 },
    );
    expect(captured.viewer!.permissionLevel).toBe(1);
  });

  it("hands a rich file's one toolbar row to the app's viewer, with the tree's toggle and Show changes", () => {
    const onShowChanges = vi.fn();
    const toggle = <button type="button">Show tree</button>;
    renderViewer(
      "docs/guide.md",
      { data: file("docs/guide.md", "# Guide") },
      { toolbarTrailing: toggle, onShowChanges },
    );
    // The viewer draws the row beside the tree, so the page draws none of its own.
    expect(captured.viewer).toMatchObject({
      besideSidebar: true,
      frameless: true,
      toolbarTrailing: toggle,
      onShowChanges,
    });
    expect(screen.queryByRole("button", { name: "Show changes" })).toBeNull();
    expect(screen.queryByRole("button", { name: "File actions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Close file" })).toBeNull();
  });

  it("shows a spinner while loading, and why a file couldn't open", () => {
    renderViewer("a.ts", { data: undefined });
    expect(screen.getByLabelText("Loading a.ts")).toBeInTheDocument();
    cleanup();
    renderViewer("a.ts", { isError: true, error: new Error("not found") } as never);
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t open a.ts: not found");
  });

  it("shows the comparison's diff for a Markdown file it deleted, where reading the file fails", () => {
    const deleted = {
      base: "comparison",
      changed: true,
      deleted: true,
      headIsWorkingCopy: true,
      query: {},
    } as ReturnType<typeof useComparisonFileDiff>;
    comparison.diff = deleted;
    renderViewer("docs/removed.md", { isError: true, error: new Error("not found") } as never);
    expect(screen.getByTestId("file-viewer")).toHaveTextContent("docs/removed.md");
    expect(captured.viewer?.comparisonDiff).toBe(deleted);
    expect(screen.queryByRole("alert")).toBeNull();
    cleanup();
    // A file the comparison doesn't list as deleted still says why it couldn't open.
    comparison.diff = {
      base: "comparison",
      changed: false,
      deleted: false,
      headIsWorkingCopy: true,
      query: {},
    } as ReturnType<typeof useComparisonFileDiff>;
    renderViewer("docs/removed.md", { isError: true, error: new Error("not found") } as never);
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t open docs/removed.md: not found");
    comparison.diff = { base: "head" };
  });

  it("keeps a rich file in the app's viewer when a background refresh fails", () => {
    const { rerender } = renderViewer("docs/guide.md", { data: file("docs/guide.md", "# Guide") });
    const viewer = screen.getByTestId("file-viewer");
    vi.mocked(useFileContent).mockReturnValue({
      data: file("docs/guide.md", "# Guide"),
      isError: true,
      error: new Error("offline"),
      isFetching: false,
    } as unknown as FileResult);
    rerender(
      <FilesPageViewer conversationId="conv_1" path="docs/guide.md" active onClose={() => {}} />,
    );
    expect(screen.getByTestId("file-viewer")).toBe(viewer);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  describe("unsaved edits", () => {
    function renderDirty() {
      const unregister = vi.fn();
      let guard: FilesPageLeaveGuard | undefined;
      const registerLeaveGuard = vi.fn((next: FilesPageLeaveGuard) => {
        guard = next;
        return unregister;
      });
      const view = renderViewer("a.ts", { data: file("a.ts", "x") }, { registerLeaveGuard });
      return { registerLeaveGuard, unregister, guard: () => guard!, ...view };
    }

    it("locks the file while a new comment is open, and guards only a typed one", async () => {
      const { registerLeaveGuard, guard, unregister } = renderDirty();
      const select = () =>
        act(() =>
          captured.editor!.commentOptions!.onSetActiveSelection({
            start_index: 0,
            end_index: 1,
            anchor_content: "x",
          }),
        );
      select();
      // Its offsets hold only while the file stays as they found it.
      expect(captured.editor!.lockedReason).toMatch(/comment you're writing/);
      // An empty box isn't unsaved work.
      expect(registerLeaveGuard).not.toHaveBeenCalled();
      const box = screen.getByPlaceholderText("Add a comment…");
      await userEvent.type(box, "Draft");
      expect(registerLeaveGuard).toHaveBeenCalledTimes(1);
      let answer: Promise<string>;
      act(() => {
        answer = guard()();
      });
      await userEvent.click(await screen.findByRole("button", { name: "Keep writing" }));
      await expect(answer!).resolves.toBe("cancel");
      expect(box).toHaveValue("Draft");
      await userEvent.clear(box);
      expect(unregister).toHaveBeenCalledTimes(1);
      await userEvent.type(box, "Again");
      // Moving to another line of this file keeps the page, so the comment is dropped here.
      act(() => {
        answer = guard()();
      });
      const dialog = await screen.findByRole("dialog");
      await userEvent.click(within(dialog).getByRole("button", { name: "Discard comment" }));
      await expect(answer!).resolves.toBe("leave");
      expect(captured.editor!.lockedReason).toBeUndefined();
      expect(captured.editor!.commentOptions!.activeSelection).toBeNull();
      // The notice's Discard comment unlocks the file too.
      select();
      await userEvent.click(screen.getByRole("button", { name: "Discard comment" }));
      expect(captured.editor!.lockedReason).toBeUndefined();
    });

    it("asks before leaving only while the file has unsaved edits", () => {
      const { registerLeaveGuard, unregister } = renderDirty();
      expect(registerLeaveGuard).not.toHaveBeenCalled();
      act(() => captured.editor!.onDirtyChange!(true));
      expect(registerLeaveGuard).toHaveBeenCalledTimes(1);
      act(() => captured.editor!.onDirtyChange!(false));
      expect(unregister).toHaveBeenCalledTimes(1);
    });

    it("leaves on Discard changes and stays on Keep editing", async () => {
      const { guard } = renderDirty();
      act(() => captured.editor!.onDirtyChange!(true));
      let answer: Promise<string>;
      act(() => {
        answer = guard()();
      });
      await userEvent.click(await screen.findByRole("button", { name: "Discard changes" }));
      await expect(answer!).resolves.toBe("leave");
      act(() => {
        answer = guard()();
      });
      await userEvent.click(await screen.findByRole("button", { name: "Keep editing" }));
      await expect(answer!).resolves.toBe("cancel");
    });

    it("keeps the editor and its leave question when a background refresh fails", () => {
      const { registerLeaveGuard, unregister, rerender } = renderDirty();
      act(() => captured.editor!.onDirtyChange!(true));
      const editor = screen.getByTestId("editor");
      // A failed refetch keeps the last content alongside the error.
      vi.mocked(useFileContent).mockReturnValue({
        data: file("a.ts", "x"),
        isError: true,
        error: new Error("offline"),
        isFetching: false,
      } as unknown as FileResult);
      rerender(
        <FilesPageViewer
          conversationId="conv_1"
          path="a.ts"
          active
          onClose={() => {}}
          registerLeaveGuard={registerLeaveGuard}
        />,
      );
      // The same editor, not a remount, so its buffer and unsaved edits stay.
      expect(screen.getByTestId("editor")).toBe(editor);
      expect(screen.queryByRole("alert")).toBeNull();
      expect(unregister).not.toHaveBeenCalled();
    });

    it("keeps the edits when the file closes while the question is open", async () => {
      const { guard, unmount } = renderDirty();
      act(() => captured.editor!.onDirtyChange!(true));
      let answer: Promise<string>;
      act(() => {
        answer = guard()();
      });
      await screen.findByRole("button", { name: "Discard changes" });
      unmount();
      await expect(answer!).resolves.toBe("cancel");
    });
  });
});
