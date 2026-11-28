// The Files page's comment marks in the real CodeMirror editor: a click on a mark, through the
// editor's own mouse handling, opens the comment it marks.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EditorView } from "@codemirror/view";
import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { type ReactNode, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { Comment } from "@/hooks/useComments";
import { type FileContentResponse, useFileContent } from "@/hooks/useFileContent";

import { FilesPageViewer } from "./FilesPageViewer";

vi.mock("@/hooks/useFileContent", () => ({
  useFileContent: vi.fn(),
  downloadWorkspaceFile: vi.fn(),
}));
// The editor's session hooks, as its own tests stub them: editable, its host online.
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => true }));
vi.mock("@/hooks/useWriteFileContent", () => ({
  useWriteFileContent: () => ({
    isPending: false,
    isError: false,
    isSuccess: false,
    reset: vi.fn(),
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

afterEach(cleanup);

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
  vi.mocked(useFileContent).mockReturnValue({
    isFetching: false,
    data: {
      object: "session.environment.filesystem.file_content",
      path: "src/greeting.py",
      content_type: null,
      encoding: "utf-8",
      content: SOURCE,
      bytes: SOURCE.length,
    } satisfies FileContentResponse,
  } as ReturnType<typeof useFileContent>);
  const onOpenComment = vi.fn();
  const { container } = render(
    <FilesPageViewer
      conversationId="conv_1"
      path="src/greeting.py"
      active
      onClose={vi.fn()}
      onOpenComment={onOpenComment}
    />,
    { wrapper: Providers },
  );

  return { container, onOpenComment };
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
