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

it("opens a comment's thread from a click on its mark in the editor", async () => {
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

  await waitFor(() => expect(container.querySelector(".cm-comment")).not.toBeNull());
  const mark = container.querySelector<HTMLElement>(".cm-comment")!;
  expect(mark).toHaveTextContent(ANCHOR);
  const view = EditorView.findFromDOM(mark)!;
  // jsdom has no layout: the pointer lands where the mark's text starts, plus a character.
  const inside = view.posAtDOM(mark) + 1;
  vi.spyOn(view, "posAtCoords").mockReturnValue(inside);
  act(() => view.dispatch({ selection: { anchor: inside } }));
  fireEvent.mouseUp(mark);
  expect(onOpenComment).toHaveBeenCalledWith("c1");
});
