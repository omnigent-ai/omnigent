// A selection handed from the Changes review to a file tab whose cached copy is older than the
// review's text, with the real file query: the tab rereads the file before it decides, so the
// copy alone never says the selected text has changed.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { toast } from "sonner";
import type { ComponentProps, ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { fileContentQuery } from "@/hooks/useFileContent";
import type * as WorkspaceApiModule from "@/lib/workspaceApi";
import type { CodeMirrorFileEditor } from "@/shell/codeMirror/CodeMirrorFileEditor";
import { COMMENT_SELECTION_MOVED } from "@/shell/commentSelectionHandoff";

import { FilesPageViewer } from "./FilesPageViewer";

// The host's files, as the workspace API reads them now; `failNext` fails that many reads, and
// `afterRead` runs once a read has landed, before the views it updates render.
const host = vi.hoisted(() => ({
  files: new Map<string, string>(),
  reads: 0,
  failNext: 0,
  afterRead: undefined as (() => void) | undefined,
}));
vi.mock("@/lib/workspaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspaceApiModule>()),
  readFileViaWorkspaceApi: async (_sessionId: string, path: string) => {
    host.reads += 1;
    if (host.failNext > 0) {
      host.failNext -= 1;
      throw new Error("host unreachable");
    }
    const content = host.files.get(path) ?? "";
    if (host.afterRead) setTimeout(host.afterRead, 0);
    return {
      object: "session.environment.filesystem.file_content",
      path,
      content_type: null,
      encoding: "utf-8",
      content,
      bytes: content.length,
    };
  },
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("@/hooks/useComments", () => ({
  useComments: () => ({ data: [], isPending: false }),
  useAddComment: () => ({ mutateAsync: vi.fn() }),
  useUpdateComment: () => ({ mutate: vi.fn() }),
  useDeleteComment: () => ({ mutate: vi.fn() }),
  useSendCommentsToAgent: () => ({ mutate: vi.fn(), isPending: false }),
}));
const captured = vi.hoisted(() => ({
  editor: null as ComponentProps<typeof CodeMirrorFileEditor> | null,
}));
vi.mock("@/shell/codeMirror/CodeMirrorFileEditor", () => ({
  CodeMirrorFileEditor: (props: ComponentProps<typeof CodeMirrorFileEditor>) => {
    captured.editor = props;
    return <div data-testid="editor">{props.content}</div>;
  },
}));

const PATH = "server/handler.py";
const BEFORE = "def handler():\n    return 'old'\n";
// The agent added a function; the review shows it and the reader selects a line in it.
const AFTER = `${BEFORE}\n\ndef farewell():\n    return 'goodbye'\n`;
const ANCHOR = "return 'goodbye'";
const SELECTED = {
  start_index: AFTER.indexOf(ANCHOR),
  end_index: AFTER.indexOf(ANCHOR) + ANCHOR.length,
  anchor_content: ANCHOR,
};

let client: QueryClient;
function Providers({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <TooltipProvider>{children}</TooltipProvider>
    </QueryClientProvider>
  );
}

function filesPage(
  active: boolean,
  commentSelection?: ComponentProps<typeof FilesPageViewer>["commentSelection"],
) {
  return (
    <FilesPageViewer
      conversationId="conv_1"
      path={PATH}
      active={active}
      onClose={() => {}}
      permissionLevel={null}
      commentSelection={commentSelection}
    />
  );
}

/** Add comment in the review, `after` milliseconds after the tab's copy was read. */
function addComment(id: string, after: number) {
  vi.setSystemTime(Date.now() + after);
  return { id, path: PATH, ...SELECTED, text: AFTER, madeAt: Date.now() };
}
// Within the five seconds a copy stays fresh, so opening the file doesn't read it by itself.
const WHILE_FRESH = 2_000;

/** Hovering the file in the tree reads it ahead. */
async function prefetch(content: string) {
  host.files.set(PATH, content);
  await client.prefetchQuery(fileContentQuery("conv_1", PATH));
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  captured.editor = null;
  host.files.clear();
  host.reads = 0;
  host.failNext = 0;
  host.afterRead = undefined;
  vi.mocked(toast.error).mockClear();
  // The file query stamps its reads with Date.now(); the clock still runs.
  vi.useFakeTimers({ toFake: ["Date"], shouldAdvanceTime: true });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("rereads a fresh prefetched copy and starts the comment on the selection", async () => {
  await prefetch(BEFORE);
  host.files.set(PATH, AFTER);
  render(filesPage(true, addComment("prefetched", WHILE_FRESH)), { wrapper: Providers });
  await waitFor(() => expect(captured.editor?.commentOptions?.activeSelection).toEqual(SELECTED));
  expect(screen.getByTestId("comments-panel")).toBeInTheDocument();
  expect(toast.error).not.toHaveBeenCalled();
  expect(host.reads).toBe(2);
});

it("rereads when a hidden tab is shown again for the selection", async () => {
  host.files.set(PATH, BEFORE);
  const view = render(filesPage(true), { wrapper: Providers });
  await waitFor(() => expect(screen.getByTestId("editor")).toHaveTextContent("old"));
  // The reader moves to the Changes tab: the file's tab stays mounted, hidden, and doesn't poll.
  view.rerender(filesPage(false));
  host.files.set(PATH, AFTER);
  // Its effect runs before the tab's own catch-up read on being shown.
  view.rerender(filesPage(true, addComment("shown again", 60_000)));
  await waitFor(() => expect(captured.editor?.commentOptions?.activeSelection).toEqual(SELECTED));
  expect(toast.error).not.toHaveBeenCalled();
  // The reread and the catch-up read send one request between them.
  expect(host.reads).toBe(2);
});

it("doesn't reread a file it first reads after the selection was made", async () => {
  // Another line changed since the review read the file; the selected one only moved down.
  const edited = `# edited\n${AFTER}`;
  host.files.set(PATH, edited);
  // The tab mounts its editor a moment after the read lands, as a browser renders it.
  host.afterRead = () => vi.setSystemTime(Date.now() + 1_000);
  render(filesPage(true, addComment("cold", 0)), { wrapper: Providers });
  await waitFor(() =>
    expect(captured.editor?.commentOptions?.activeSelection).toEqual({
      ...SELECTED,
      start_index: edited.indexOf(ANCHOR),
      end_index: edited.indexOf(ANCHOR) + ANCHOR.length,
    }),
  );
  expect(toast.error).not.toHaveBeenCalled();
  expect(host.reads).toBe(1);
});

it("says the text changed only when the reread lacks it, and reads no more", async () => {
  await prefetch(BEFORE);
  // The agent rewrote the file again after the review showed it.
  host.files.set(PATH, "def handler():\n    pass\n");
  render(filesPage(true, addComment("rewritten", WHILE_FRESH)), { wrapper: Providers });
  await waitFor(() => expect(toast.error).toHaveBeenCalledWith(COMMENT_SELECTION_MOVED));
  expect(toast.error).toHaveBeenCalledTimes(1);
  expect(captured.editor?.commentOptions?.activeSelection).toBeNull();
  expect(host.reads).toBe(2);
});

it("keeps the selection through a failed reread, until a read succeeds", async () => {
  await prefetch(BEFORE);
  host.files.set(PATH, AFTER);
  host.failNext = 1;
  render(filesPage(true, addComment("unreachable", WHILE_FRESH)), { wrapper: Providers });
  await waitFor(() => expect(host.reads).toBe(2));
  await waitFor(() =>
    expect(client.getQueryState(["file-content", "conv_1", PATH])?.status).toBe("error"),
  );
  expect(toast.error).not.toHaveBeenCalled();
  expect(captured.editor?.commentOptions?.activeSelection).toBeNull();
  expect(host.reads).toBe(2);
  // The next poll reaches the host.
  await act(() => client.refetchQueries({ queryKey: ["file-content", "conv_1", PATH] }));
  await waitFor(() => expect(captured.editor?.commentOptions?.activeSelection).toEqual(SELECTED));
  expect(toast.error).not.toHaveBeenCalled();
});
