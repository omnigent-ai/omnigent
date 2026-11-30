// The Files page's comment marks in the real CodeMirror editor: a click on a mark, through the
// editor's own mouse handling, opens the comment it marks; unsaved edits hide the marks until
// they're saved.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EditorView } from "@codemirror/view";
import { EditorState } from "@codemirror/state";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type ReactNode, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { Comment } from "@/hooks/useComments";
import { fetchFileContent, type FileContentResponse, useFileContent } from "@/hooks/useFileContent";
import { useCanEdit } from "@/hooks/usePermissions";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useWriteFileContent } from "@/hooks/useWriteFileContent";

import { FilesPageViewer } from "./FilesPageViewer";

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
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: vi.fn(() => true) }));
// Saving is off unless a case gives it a write.
const saving = vi.hoisted(() => ({
  write: undefined as ((...args: unknown[]) => unknown) | undefined,
}));
vi.mock("@/hooks/useWriteFileContent", () => ({
  useWriteFileContent: vi.fn(() => ({
    isPending: false,
    isError: false,
    isSuccess: false,
    reset: vi.fn(),
    mutateAsync: saving.write,
  })),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(() => true),
  useSessionHostOnline: () => false,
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
  vi.useRealTimers();
  vi.restoreAllMocks();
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

describe("FilesPageViewer retained editors", () => {
  function setup() {
    vi.useFakeTimers();
    const saveA = vi.fn().mockResolvedValue(undefined);
    const saveB = vi.fn().mockResolvedValue(undefined);
    comments.list = [];
    host.content = SOURCE;
    vi.mocked(useFileContent).mockReturnValue(fileResult(SOURCE));
    vi.mocked(useCanEdit).mockReturnValue(true);
    vi.mocked(useSessionRunnerOnline).mockReturnValue(true);
    vi.mocked(fetchFileContent).mockResolvedValue(fileResult(SOURCE).data!);
    vi.mocked(useWriteFileContent).mockImplementation(
      (session) =>
        ({
          isPending: false,
          isError: false,
          reset: vi.fn(),
          mutateAsync: session === "conv_a" ? saveA : saveB,
        }) as unknown as ReturnType<typeof useWriteFileContent>,
    );
    const registerLeaveGuard = vi.fn((_guard: () => Promise<"leave" | "cancel">) => vi.fn());
    const page = (session: string, path = "src/greeting.py") => (
      <FilesPageViewer
        conversationId={session}
        path={path}
        active
        onClose={() => {}}
        registerLeaveGuard={registerLeaveGuard}
      />
    );
    const utils = render(page("conv_a"), { wrapper: Providers });
    const view = EditorView.findFromDOM(utils.container.querySelector<HTMLElement>(".cm-editor")!)!;
    const edit = () =>
      act(() =>
        view.dispatch({ changes: { from: 0, insert: "# edit\n" }, userEvent: "input.type" }),
      );
    const show = (session: string, path?: string) => utils.rerender(page(session, path));
    const tick = async () => act(async () => vi.advanceTimersByTime(1000));
    return { ...utils, view, edit, show, tick, saveA, saveB, registerLeaveGuard };
  }

  it("saves A to A after a same-path session switch, without B inheriting the leave guard", async () => {
    const { edit, show, tick, saveA, saveB, registerLeaveGuard } = setup();
    edit();
    expect(registerLeaveGuard).toHaveBeenCalledOnce();
    const unregister = registerLeaveGuard.mock.results[0]!.value;
    registerLeaveGuard.mockClear();
    show("conv_b");
    expect(unregister).toHaveBeenCalledOnce();
    expect(registerLeaveGuard).not.toHaveBeenCalled();
    await tick();
    expect(saveA).toHaveBeenCalledWith({ path: "src/greeting.py", content: "# edit\n" + SOURCE });
    expect(saveB).not.toHaveBeenCalled();
  });

  it("retains the same offline instance and unload warning until it saves", async () => {
    const { edit, show, tick, saveA, saveB, view, container } = setup();
    vi.mocked(useSessionRunnerOnline).mockImplementation((session) => session !== "conv_a");
    show("conv_a");
    edit();
    show("conv_b");
    await tick();
    expect(view.dom).toBeInTheDocument();
    expect(view.dom.closest("[hidden]")).toHaveAttribute("inert");
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    show("conv_a");
    expect(container.querySelector(".cm-editor")).toBe(view.dom);
    expect(view.state.doc.toString()).toBe("# edit\n" + SOURCE);
    expect(saveA).not.toHaveBeenCalled();
    expect(saveB).not.toHaveBeenCalled();
    show("conv_b");
    vi.mocked(useSessionRunnerOnline).mockReturnValue(true);
    show("conv_b");
    await act(async () => {});
    expect(saveA).toHaveBeenCalledOnce();
    expect(view.dom).not.toBeInTheDocument();
    expect(container.querySelectorAll(".cm-editor")).toHaveLength(1);
  });

  it.each([null, "load", "keep"])(
    "keeps an in-flight check bound to A (conflict choice: %s)",
    async (choice) => {
      const external = choice !== null;
      const { edit, show, tick, saveA, saveB, view } = setup();
      let finish!: (result: FileContentResponse) => void;
      vi.mocked(fetchFileContent).mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      edit();
      await tick();
      show("conv_b");
      const server = fileResult(external ? "# external\n" : SOURCE).data!;
      vi.mocked(fetchFileContent).mockResolvedValue(server);
      await act(async () => finish(server));
      expect(saveB).not.toHaveBeenCalled();
      expect(saveA).toHaveBeenCalledTimes(external ? 0 : 1);
      if (external) {
        expect(screen.queryByRole("button", { name: "Keep mine" })).not.toBeInTheDocument();
        show("conv_a");
        expect(view.state.doc.toString()).toBe("# edit\n" + SOURCE);
        expect(screen.getByRole("button", { name: "Keep mine" })).toBeInTheDocument();
        fireEvent.click(
          screen.getByRole("button", { name: choice === "load" ? "Load latest" : "Keep mine" }),
        );
        await act(async () => {});
        expect(view.state.doc.toString()).toBe(
          choice === "load" ? "# external\n" : "# edit\n" + SOURCE,
        );
        expect(saveA).toHaveBeenCalledTimes(choice === "load" ? 0 : 1);
        expect(saveB).not.toHaveBeenCalled();
      }
    },
  );

  it("cancels a pending leave confirmation when its owner is hidden", async () => {
    const { edit, show, registerLeaveGuard, view } = setup();
    edit();
    let leave!: Promise<"leave" | "cancel">;
    act(() => {
      leave = registerLeaveGuard.mock.calls.at(-1)![0]!();
    });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    show("conv_b");
    await expect(leave).resolves.toBe("cancel");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    show("conv_a");
    expect(view.state.doc.toString()).toBe("# edit\n" + SOURCE);
  });

  it("still saves the outgoing file on an online same-session path switch", async () => {
    const { edit, show, tick, saveA } = setup();
    edit();
    show("conv_a", "src/other.py");
    await tick();
    expect(saveA).toHaveBeenCalledWith({ path: "src/greeting.py", content: "# edit\n" + SOURCE });
  });

  it("retains edits read-only after losing access, allows leaving, and saves if access returns", async () => {
    const { edit, show, tick, saveA, saveB, view, registerLeaveGuard } = setup();
    edit();
    show("conv_b");
    vi.mocked(useCanEdit).mockImplementation((session) => session !== "conv_a");
    show("conv_b");
    await tick();
    expect(saveA).not.toHaveBeenCalled();
    show("conv_a");
    expect(view.state.doc.toString()).toBe("# edit\n" + SOURCE);
    expect(view.state.facet(EditorState.readOnly)).toBe(true);
    let leave!: Promise<"leave" | "cancel">;
    act(() => {
      leave = registerLeaveGuard.mock.calls.at(-1)![0]!();
    });
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    await expect(leave).resolves.toBe("cancel");
    show("conv_b");
    vi.mocked(useCanEdit).mockReturnValue(true);
    show("conv_b");
    await act(async () => {});
    expect(saveA).toHaveBeenCalledOnce();
    expect(view.dom).not.toBeInTheDocument();
    expect(saveB).not.toHaveBeenCalled();
  });
});
