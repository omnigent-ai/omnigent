// The Files page's comment marks in the real CodeMirror editor: a click on a mark, through the
// editor's own mouse handling, opens the comment it marks; unsaved edits hide the marks until
// they're saved.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EditorView } from "@codemirror/view";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type ComponentProps, type ReactNode, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { Comment } from "@/hooks/useComments";
import { type FileContentResponse, useFileContent } from "@/hooks/useFileContent";
import type { FileViewer } from "@/shell/FileViewer";

import { FilesPageViewer } from "./FilesPageViewer";

const viewer = vi.hoisted(() => ({ props: null as ComponentProps<typeof FileViewer> | null }));
vi.mock("@/shell/FileViewer", () => ({
  FileViewer: (props: ComponentProps<typeof FileViewer>) => {
    viewer.props = props;
    return <div data-testid="app-viewer" />;
  },
}));
vi.mock("@/hooks/useComparisonFileDiff", () => ({
  useComparisonFileDiff: () => ({ base: "head" }),
}));

// What the host holds, as the editor reads it back before a save.
const host = vi.hoisted(() => ({ content: "" }));
vi.mock("@/hooks/useFileContent", () => ({
  useFileContent: vi.fn(),
  downloadWorkspaceFile: vi.fn(),
  fetchFileContent: vi.fn(async (_conversationId: string, path: string) => ({
    object: "session.environment.filesystem.file_content",
    path,
    content_type: null,
    encoding: "utf-8",
    content: host.content,
    bytes: host.content.length,
  })),
}));
// The editor's session hooks, as its own tests stub them: editable, its host online.
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => true }));
// Saving is off unless a case gives it a write.
const saving = vi.hoisted(() => ({
  write: undefined as ((...args: unknown[]) => unknown) | undefined,
}));
vi.mock("@/hooks/useWriteFileContent", () => ({
  useWriteFileContent: () => ({
    isPending: false,
    isError: false,
    isSuccess: false,
    reset: vi.fn(),
    mutateAsync: saving.write,
  }),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: () => true,
  useSessionHostOnline: () => true,
}));
const SOURCE = 'def greet(name):\n    return "hello " + name\n';
const ANCHOR = '"hello " + name';
const comments = vi.hoisted(() => ({ list: [] as Comment[] }));
vi.mock("@/hooks/useComments", () => ({
  useComments: () => ({ data: comments.list }),
}));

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

afterEach(() => {
  cleanup();
  saving.write = undefined;
});

function fileResult(content: string) {
  return {
    isFetching: false,
    data: {
      object: "session.environment.filesystem.file_content",
      path: "src/greeting.py",
      content_type: null,
      encoding: "utf-8",
      content,
      bytes: content.length,
    } satisfies FileContentResponse,
  } as ReturnType<typeof useFileContent>;
}

/** The greeting file with one comment on `ANCHOR`, in the page's real editor. */
function renderCommentedFile() {
  const start = SOURCE.indexOf(ANCHOR);
  comments.list = [
    {
      id: "c1",
      conversation_id: "conv_1",
      path: "src/greeting.py",
      start_index: start,
      end_index: start + ANCHOR.length,
      body: "Use an f-string here.",
      status: "draft",
      created_at: 1,
      updated_at: 1,
      anchor_content: ANCHOR,
      created_by: null,
    },
  ];
  host.content = SOURCE;
  vi.mocked(useFileContent).mockReturnValue(fileResult(SOURCE));
  const onOpenComment = vi.fn();
  const onClose = vi.fn();
  const page = () => (
    <FilesPageViewer
      conversationId="conv_1"
      path="src/greeting.py"
      active
      onClose={onClose}
      onOpenComment={onOpenComment}
    />
  );
  const { container, rerender } = render(page(), { wrapper: Providers });
  /** The host now holds `content`, and the page's file has it, as a save leaves them. */
  const hostHolds = (content: string) => {
    host.content = content;
    vi.mocked(useFileContent).mockReturnValue(fileResult(content));
    rerender(page());
  };
  return { container, onOpenComment, hostHolds };
}

/** The text the marks cover, which syntax highlighting may split across several spans. */
function markedText(container: HTMLElement): string {
  return [...container.querySelectorAll(".cm-comment")].map((mark) => mark.textContent).join("");
}

/** Click at document position `position`, through the editor's own mouse handling. */
function clickAt(view: EditorView, target: HTMLElement, position: number) {
  // jsdom has no layout, so the pointer's position is stubbed.
  vi.spyOn(view, "posAtCoords").mockReturnValue(position);
  act(() => view.dispatch({ selection: { anchor: position } }));
  fireEvent.mouseUp(target);
}

it("opens a comment's thread from a click on its mark in the editor", async () => {
  const { container, onOpenComment } = renderCommentedFile();
  await waitFor(() => expect(container.querySelector(".cm-comment")).not.toBeNull());
  const mark = container.querySelector<HTMLElement>(".cm-comment")!;
  expect(mark).toHaveTextContent(ANCHOR);
  const view = EditorView.findFromDOM(mark)!;
  clickAt(view, mark, view.posAtDOM(mark) + 1);
  expect(onOpenComment).toHaveBeenCalledWith("c1");
});

it("hands a new editor selection to the app viewer", async () => {
  const { container, onOpenComment } = renderCommentedFile();
  const view = EditorView.findFromDOM(container.querySelector<HTMLElement>(".cm-editor")!)!;
  vi.spyOn(view, "coordsAtPos").mockReturnValue({ left: 40, right: 41, top: 80, bottom: 96 });
  act(() => {
    view.focus();
    view.dispatch({ selection: { anchor: 0, head: 3 } });
  });
  fireEvent.click(await screen.findByRole("button", { name: "Add comment" }));
  expect(screen.getByTestId("app-viewer")).toBeInTheDocument();
  expect(onOpenComment).not.toHaveBeenCalled();
  expect(viewer.props?.initialSelection).toEqual({
    start_index: 0,
    end_index: 3,
    anchor_content: "def",
  });
  expect(viewer.props?.position).toEqual({ line: 1 });
});

it("neither marks nor opens a comment while the file has unsaved edits", async () => {
  const { container, onOpenComment } = renderCommentedFile();
  await waitFor(() => expect(container.querySelector(".cm-comment")).not.toBeNull());
  const mark = container.querySelector<HTMLElement>(".cm-comment")!;
  const view = EditorView.findFromDOM(mark)!;
  const markStart = view.posAtDOM(mark);
  // An unsaved edit above the mark; saving is stubbed out, so it stays unsaved.
  const inserted = "# moved\n";
  act(() => view.dispatch({ changes: { from: 0, insert: inserted } }));
  await waitFor(() => expect(container.querySelector(".cm-comment")).toBeNull());
  // Neither where the mark was nor where it moved to opens the thread, which would leave the edit.
  clickAt(view, view.contentDOM, markStart + 1);
  clickAt(view, view.contentDOM, markStart + inserted.length + 1);
  expect(onOpenComment).not.toHaveBeenCalled();
  expect(view.state.doc.toString()).toBe(inserted + SOURCE);
});

it("marks the comment again at its new place once the edits are saved", async () => {
  const write = vi.fn();
  saving.write = write;
  const { container, onOpenComment, hostHolds } = renderCommentedFile();
  // A save puts the saved text in the page's file before the editor counts as saved.
  write.mockImplementation(async ({ content }: { content: string }) => hostHolds(content));
  await waitFor(() => expect(container.querySelector(".cm-comment")).not.toBeNull());
  const view = EditorView.findFromDOM(container.querySelector<HTMLElement>(".cm-editor")!)!;
  const inserted = "# moved\n";
  act(() => view.dispatch({ changes: { from: 0, insert: inserted }, userEvent: "input.type" }));
  await waitFor(() => expect(container.querySelector(".cm-comment")).toBeNull());

  // ⌘S saves the edit.
  await act(async () => {
    fireEvent.keyDown(
      view.contentDOM,
      /Mac/.test(navigator.platform) ? { key: "s", metaKey: true } : { key: "s", ctrlKey: true },
    );
  });
  await waitFor(() =>
    expect(write).toHaveBeenCalledWith({ path: "src/greeting.py", content: inserted + SOURCE }),
  );

  // The mark is back where its text moved to, and a click there opens its thread.
  await waitFor(() => expect(markedText(container)).toBe(ANCHOR));
  const mark = container.querySelector<HTMLElement>(".cm-comment")!;
  expect(view.posAtDOM(mark)).toBe((inserted + SOURCE).indexOf(ANCHOR));
  clickAt(view, mark, view.posAtDOM(mark) + 1);
  expect(onOpenComment).toHaveBeenCalledWith("c1");
});
