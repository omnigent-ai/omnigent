// Tests for the read-only copy button in MarkdownRichTextViewer.
//
// MarkdownRichTextViewer has two modes controlled by `useCanEdit`:
//   - canEdit=true:  shows the MarkdownEditorToolbar (which has its own
//     copy button) and no overlay button.
//   - canEdit=false: shows a standalone "Copy" overlay button that
//     writes the raw `content` prop to the clipboard.
//
// These tests cover the read-only path. The TipTap editor and all
// comment/toolbar plugins are mocked to null so that jsdom doesn't need
// to exercise ProseMirror or markdown parsing APIs.

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MarkdownRichTextViewer } from "./MarkdownRichTextViewer";
import { FileViewerContext } from "./FileViewerContext";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import type * as workspaceImage from "./TipTapWorkspaceImage";

// ── Module mocks ──────────────────────────────────────────────────────────

// Stub TipTap so jsdom doesn't need a real ProseMirror DOM environment.
vi.mock("@tiptap/react", () => ({
  useEditor: vi.fn().mockReturnValue(null),
  EditorContent: (props: { className?: string }) => (
    <div data-testid="editor-content" className={props.className} />
  ),
}));
vi.mock("@tiptap/markdown", () => ({
  Markdown: { configure: vi.fn().mockReturnValue({}) },
}));
vi.mock("@tiptap/starter-kit", () => ({ StarterKit: { configure: vi.fn().mockReturnValue({}) } }));
vi.mock("@tiptap/extension-table", () => ({
  Table: { configure: vi.fn().mockReturnValue({}) },
  TableRow: {},
  TableCell: {},
  TableHeader: {},
}));
vi.mock("@tiptap/extension-list", () => ({
  ListItem: { extend: vi.fn().mockReturnValue({}) },
  TaskList: {},
  TaskItem: { configure: vi.fn().mockReturnValue({}) },
}));
vi.mock("./tiptapBoundedTokenizers", () => ({
  BoundedTaskList: {},
  BoundedTable: { configure: vi.fn().mockReturnValue({}) },
}));
vi.mock("./tiptapOrderedList", () => ({ AlignedOrderedList: {} }));
vi.mock("./TipTapGitHubAlert", () => ({ GitHubAlertBlockquote: {} }));
vi.mock("./TipTapHtmlPassthrough", () => ({ HtmlPassthrough: {} }));
vi.mock("./tiptapMarkdownPatches", () => ({
  installMarkdownSerializerPatch: vi.fn(),
  installMarkdownParserPatch: vi.fn(),
}));
vi.mock("./TipTapWorkspaceImage", async (importOriginal) => ({
  ...(await importOriginal<typeof workspaceImage>()),
  createWorkspaceImageExtension: vi.fn().mockReturnValue({}),
  ImageAwareLink: { configure: vi.fn().mockReturnValue({}) },
}));
vi.mock("@/lib/openLinkInApp", () => ({ followLinkWithPopupFallback: vi.fn() }));
vi.mock("./TipTapCommentExtension", () => ({
  createCommentDecorationExtension: vi.fn().mockReturnValue({}),
  commentDecorationKey: {},
}));

// Null out sibling components.
vi.mock("./MarkdownCommentPlugin", () => ({ MarkdownCommentPlugin: () => null }));
vi.mock("./MarkdownEditorToolbar", () => ({ ToolbarPlugin: () => null }));

vi.mock("@/hooks/usePermissions", () => {
  const useCanEdit = vi.fn();
  // A read-only viewer can't comment either; comment-only tests override this.
  return { useCanEdit, useCanComment: vi.fn((id: string) => useCanEdit(id)) };
});
vi.mock("./useMarkdownEditorSync", () => ({ useMarkdownEditorSync: vi.fn() }));
vi.mock("@/hooks/useWriteFileContent", () => ({ useWriteFileContent: vi.fn() }));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => {
  const actual = await importOriginal<typeof workspaceChangedFiles>();
  return { ...actual, useSessionActive: vi.fn() };
});

import * as permissions from "@/hooks/usePermissions";
import * as syncHook from "./useMarkdownEditorSync";
import * as writeHook from "@/hooks/useWriteFileContent";
import * as runnerHook from "@/hooks/RunnerHealthProvider";
import * as workspaceChangedFiles from "@/hooks/useWorkspaceChangedFiles";

// ── Helpers ───────────────────────────────────────────────────────────────

function makeSyncResult(
  overrides: Partial<ReturnType<typeof syncHook.useMarkdownEditorSync>> = {},
) {
  return {
    editorKey: 1,
    isDirty: false,
    setDirty: vi.fn(),
    hasExternalUpdate: false,
    discardAndApplyExternal: vi.fn(),
    dismissExternalUpdate: vi.fn(),
    markSaved: vi.fn(),
    beginServerCheck: vi.fn(() => () => "write"),
    ...overrides,
  };
}

function setupReadOnlyHooks() {
  vi.mocked(permissions.useCanEdit).mockReturnValue(false);
  vi.mocked(syncHook.useMarkdownEditorSync).mockReturnValue(makeSyncResult());
  vi.mocked(writeHook.useWriteFileContent).mockReturnValue({
    isPending: false,
    isError: false,
    reset: vi.fn(),
    mutateAsync: vi.fn(),
  } as unknown as ReturnType<typeof writeHook.useWriteFileContent>);
  vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(undefined);
  vi.mocked(workspaceChangedFiles.useSessionActive).mockReturnValue(false);
}

function setupEditHooks(
  syncOverrides: Partial<ReturnType<typeof syncHook.useMarkdownEditorSync>> = {},
  sessionActive = false,
) {
  vi.mocked(permissions.useCanEdit).mockReturnValue(true);
  vi.mocked(syncHook.useMarkdownEditorSync).mockReturnValue(makeSyncResult(syncOverrides));
  vi.mocked(writeHook.useWriteFileContent).mockReturnValue({
    isPending: false,
    isError: false,
    reset: vi.fn(),
    mutateAsync: vi.fn(),
  } as unknown as ReturnType<typeof writeHook.useWriteFileContent>);
  vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(undefined);
  vi.mocked(workspaceChangedFiles.useSessionActive).mockReturnValue(sessionActive);
}

const openFile = vi.fn();
const fileViewerContext = {
  openFile,
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "conv_1",
  workspaceRoot: "/ws",
  workspaceHome: null,
};

function renderViewer(content: string, truncated = false, path = "/test.md") {
  return render(
    <FileViewerContext.Provider value={fileViewerContext}>
      <MarkdownRichTextViewer
        content={content}
        conversationId="conv_1"
        path={path}
        isSettled={true}
        truncated={truncated}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
      />
    </FileViewerContext.Provider>,
  );
}

// ── Test suite ────────────────────────────────────────────────────────────

beforeEach(() => {
  setupReadOnlyHooks();
  openFile.mockClear();
  vi.mocked(followLinkWithPopupFallback).mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.getSelection()?.removeAllRanges();
  cleanup();
});

describe("MarkdownRichTextViewer large documents", () => {
  it("marks a long document so offscreen blocks skip layout", () => {
    renderViewer("a".repeat(64 * 1024 + 1));
    expect(screen.getByTestId("editor-content")).toHaveClass("tiptap-md-large");
  });

  it("leaves a short document on full layout", () => {
    renderViewer("# Short");
    expect(screen.getByTestId("editor-content")).not.toHaveClass("tiptap-md-large");
  });
});

describe("MarkdownRichTextViewer read-only copy button", () => {
  it("renders a Copy button in read-only mode", () => {
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } });

    renderViewer("# Hello");

    // Button must be present so the user can copy the document.
    expect(screen.getByTitle("Copy")).toBeDefined();
  });

  it("calls navigator.clipboard.writeText with the raw content when clicked", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    renderViewer("# Hello\n\nWorld");

    fireEvent.click(screen.getByTitle("Copy"));

    // The full raw markdown string must be written to the clipboard
    // unchanged so the recipient gets proper markdown.
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith("# Hello\n\nWorld");
    });
  });

  it("shows 'Copied!' text immediately after a successful copy", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    renderViewer("content");

    fireEvent.click(screen.getByTitle("Copy"));

    // Visual confirmation that the copy succeeded — the label changes
    // to "Copied!" until the 2-second reset fires.
    await waitFor(() => {
      expect(screen.getByText("Copied!")).toBeDefined();
    });
  });

  it("does not render the Copy button in edit mode (toolbar handles it)", () => {
    // canEdit=true: the MarkdownEditorToolbar is shown instead, which
    // has its own copy button. The overlay button must not appear to
    // avoid duplicate copy controls.
    vi.mocked(permissions.useCanEdit).mockReturnValue(true);
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn() } });

    renderViewer("content");

    expect(screen.queryByTitle("Copy")).toBeNull();
  });
});

// ── Banner tests ───────────────────────────────────────────────────────────

describe("MarkdownRichTextViewer dirty banners", () => {
  it("shows the 'Unsaved changes' banner while dirty and online but not yet writing", () => {
    // runnerOnline undefined → saveDisabled false; isPending false (default
    // writeFile mock) → still in the debounce window, so the banner reads
    // "Unsaved changes —", not "Saving…".
    setupEditHooks({ isDirty: true, hasExternalUpdate: false });
    renderViewer("content");
    expect(screen.getByText(/Unsaved changes — commenting is available once saved/)).toBeDefined();
    expect(screen.queryByText(/Saving…/)).toBeNull();
    expect(screen.queryByText(/Runner offline/)).toBeNull();
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("shows 'Saving…' in the banner once a write is in flight", () => {
    setupEditHooks({ isDirty: true, hasExternalUpdate: false });
    // Override the write hook to report an in-flight PUT.
    vi.mocked(writeHook.useWriteFileContent).mockReturnValue({
      isPending: true,
      isError: false,
      reset: vi.fn(),
      mutateAsync: vi.fn(),
    } as unknown as ReturnType<typeof writeHook.useWriteFileContent>);
    renderViewer("content");
    expect(screen.getByText(/Saving… commenting is available once saved/)).toBeDefined();
    expect(screen.queryByText(/Unsaved changes/)).toBeNull();
  });

  it("shows the offline banner when dirty and the workspace is unreachable", () => {
    // Runner down with no host to serve the workspace: autosave can't run, so
    // the banner explains edits will flush on reconnect rather than "Saving…".
    setupEditHooks({ isDirty: true, hasExternalUpdate: false });
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(false);
    vi.mocked(runnerHook.useSessionHostOnline).mockReturnValue(null);
    renderViewer("content");
    expect(screen.getByText(/Runner offline/)).toBeDefined();
    expect(screen.queryByText(/Saving…/)).toBeNull();
  });

  it("shows external update banner instead when dirty and hasExternalUpdate", () => {
    setupEditHooks({ isDirty: true, hasExternalUpdate: true });
    renderViewer("content");
    expect(screen.getByText(/modified externally/)).toBeDefined();
    expect(screen.queryByText("Save your changes to enable commenting on selections.")).toBeNull();
  });

  it("shows 'Keep mine' and 'Load latest' buttons in the external update banner", () => {
    setupEditHooks({ isDirty: true, hasExternalUpdate: true });
    renderViewer("content");
    expect(screen.getByText("Keep mine")).toBeDefined();
    expect(screen.getByText("Load latest")).toBeDefined();
  });

  it("calls dismissExternalUpdate when 'Keep mine' is clicked", () => {
    const dismissExternalUpdate = vi.fn();
    setupEditHooks({ isDirty: true, hasExternalUpdate: true, dismissExternalUpdate });
    renderViewer("content");
    fireEvent.click(screen.getByText("Keep mine"));
    expect(dismissExternalUpdate).toHaveBeenCalledOnce();
  });

  it("calls discardAndApplyExternal when 'Load latest' is clicked", () => {
    const discardAndApplyExternal = vi.fn();
    setupEditHooks({ isDirty: true, hasExternalUpdate: true, discardAndApplyExternal });
    renderViewer("content");
    fireEvent.click(screen.getByText("Load latest"));
    expect(discardAndApplyExternal).toHaveBeenCalledOnce();
  });

  it("shows no banner when the editor is clean", () => {
    setupEditHooks({ isDirty: false, hasExternalUpdate: false });
    renderViewer("content");
    expect(screen.queryByText(/commenting is available once saved/)).toBeNull();
    expect(screen.queryByText(/Runner offline/)).toBeNull();
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("shows no banner in read-only mode even when dirty", () => {
    // read-only viewers cannot edit, so banners about saving/commenting
    // are irrelevant and must not appear.
    vi.mocked(permissions.useCanEdit).mockReturnValue(false);
    vi.mocked(syncHook.useMarkdownEditorSync).mockReturnValue(
      makeSyncResult({ isDirty: true, hasExternalUpdate: true }),
    );
    renderViewer("content");
    expect(screen.queryByText(/modified externally/)).toBeNull();
    expect(screen.queryByText(/Runner offline/)).toBeNull();
    expect(screen.queryByText(/commenting is available once saved/)).toBeNull();
  });
});

// ── Agent-running warning ─────────────────────────────────────────────────────

describe("MarkdownRichTextViewer agent-running warning", () => {
  it("shows the warning when the session is active and the editor is clean", () => {
    // Agent turn in flight + editable + not yet dirty → warn before the user edits.
    setupEditHooks({ isDirty: false, hasExternalUpdate: false }, true);
    renderViewer("content");
    expect(screen.getByText(/Omnigent is still working/)).toBeDefined();
  });

  it("hides the warning when the session is idle", () => {
    // Turn finished — no need to warn any longer.
    setupEditHooks({ isDirty: false, hasExternalUpdate: false }, false);
    renderViewer("content");
    expect(screen.queryByText(/Omnigent is still working/)).toBeNull();
  });

  it("hides the warning in read-only mode even when session is active", () => {
    // Read-only viewers can't edit, so the warning is irrelevant.
    vi.mocked(permissions.useCanEdit).mockReturnValue(false);
    vi.mocked(syncHook.useMarkdownEditorSync).mockReturnValue(makeSyncResult());
    vi.mocked(writeHook.useWriteFileContent).mockReturnValue({
      isPending: false,
      isError: false,
      reset: vi.fn(),
      mutateAsync: vi.fn(),
    } as unknown as ReturnType<typeof writeHook.useWriteFileContent>);
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(undefined);
    vi.mocked(workspaceChangedFiles.useSessionActive).mockReturnValue(true);
    renderViewer("content");
    expect(screen.queryByText(/Omnigent is still working/)).toBeNull();
  });

  it("hides the warning once the user starts editing (isDirty=true)", () => {
    // User has already started editing — don't stack a pre-edit warning on top
    // of the unsaved-changes banner.
    setupEditHooks({ isDirty: true, hasExternalUpdate: false }, true);
    renderViewer("content");
    expect(screen.queryByText(/Omnigent is still working/)).toBeNull();
    // The normal dirty banner is still visible instead.
    expect(screen.getByText(/commenting is available once saved/)).toBeDefined();
  });

  it("hides the warning when a conflict banner has taken over", () => {
    // Conflict banner takes priority — both would be at the same position,
    // so only the conflict (more actionable) should show.
    setupEditHooks({ isDirty: true, hasExternalUpdate: true }, true);
    renderViewer("content");
    expect(screen.queryByText(/Omnigent is still working/)).toBeNull();
    expect(screen.getByText(/modified externally/)).toBeDefined();
  });
});

// ── Link following ───────────────────────────────────────────────────────────

describe("MarkdownRichTextViewer link following", () => {
  const HREF = "https://omnigent.ai/docs/build/harnesses";

  // The TipTap editor (and the links it renders, incl. those in table cells)
  // is mocked to null here, so inject an anchor into the scroll container to
  // exercise the container's click handler directly.
  function clickLink(
    container: HTMLElement,
    eventInit: Parameters<typeof fireEvent.click>[1] = {},
    href = HREF,
    mouseDownInit = eventInit,
  ) {
    const scroll = container.querySelector(".overflow-auto");
    if (!scroll) throw new Error("scroll container not found");
    const anchor = document.createElement("a");
    anchor.setAttribute("href", href);
    const label = document.createElement("strong");
    label.textContent = "harnesses";
    anchor.appendChild(label);
    scroll.appendChild(anchor);
    fireEvent.mouseDown(label, mouseDownInit);
    return fireEvent.click(label, eventInit);
  }

  it("opens a link in a new tab on a plain click in read-only mode", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    setupReadOnlyHooks();
    const { container } = renderViewer("[harnesses](" + HREF + ")");

    clickLink(container);

    // Read-only: nothing to edit, so any link click should follow.
    expect(open).toHaveBeenCalledWith(HREF, "_blank", "noopener,noreferrer");
  });

  it("opens a link with one plain click in edit mode, including a formatted label", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    setupEditHooks();
    const { container } = renderViewer("[harnesses](" + HREF + ")");

    clickLink(container);

    expect(open).toHaveBeenCalledExactlyOnceWith(HREF, "_blank", "noopener,noreferrer");
    expect(followLinkWithPopupFallback).toHaveBeenCalledWith(expect.anything(), HREF, "conv_1");
  });

  it("follows a link on ⌘/Ctrl+click in edit mode (escape hatch)", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    setupEditHooks();
    const { container } = renderViewer("[harnesses](" + HREF + ")");

    clickLink(container, { metaKey: true });
    expect(open).toHaveBeenCalledWith(HREF, "_blank", "noopener,noreferrer");

    open.mockClear();
    clickLink(container, { ctrlKey: true });
    expect(open).toHaveBeenCalledWith(HREF, "_blank", "noopener,noreferrer");
  });

  it("does not open twice when the shared link handler consumes the click", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    vi.mocked(followLinkWithPopupFallback).mockImplementation((event) => event.preventDefault());
    setupEditHooks();
    const { container } = renderViewer("content");

    clickLink(container);

    expect(followLinkWithPopupFallback).toHaveBeenCalledOnce();
    expect(open).not.toHaveBeenCalled();
  });

  it.each([{ altKey: true }, { shiftKey: true }])(
    "keeps %j available for caret placement and selection in edit mode",
    (eventInit) => {
      const open = vi.fn();
      vi.stubGlobal("open", open);
      setupEditHooks();
      const { container } = renderViewer("content");

      expect(clickLink(container, eventInit)).toBe(false);

      expect(open).not.toHaveBeenCalled();
      expect(followLinkWithPopupFallback).not.toHaveBeenCalled();
    },
  );

  it("does not navigate when selecting link text", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    setupEditHooks();
    const { container } = renderViewer("content");
    vi.spyOn(window, "getSelection").mockReturnValue({ isCollapsed: false } as Selection);

    expect(
      clickLink(container, { clientX: 40, clientY: 10 }, HREF, { clientX: 10, clientY: 10 }),
    ).toBe(false);

    expect(open).not.toHaveBeenCalled();
    expect(followLinkWithPopupFallback).not.toHaveBeenCalled();
  });

  it("follows a fresh click even before the editor collapses a previous selection", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    setupEditHooks();
    const { container } = renderViewer("content");
    vi.spyOn(window, "getSelection").mockReturnValue({ isCollapsed: false } as Selection);

    clickLink(container, { clientX: 10, clientY: 10 });

    expect(open).toHaveBeenCalledExactlyOnceWith(HREF, "_blank", "noopener,noreferrer");
  });

  it.each([true, false])("opens relative files in the viewer (canEdit=%s)", (canEdit) => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    if (canEdit) setupEditHooks();
    const { container } = renderViewer("content", false, "docs/guide.md");

    expect(clickLink(container, {}, "../notes/plan%20draft.md#steps")).toBe(false);

    expect(openFile).toHaveBeenCalledExactlyOnceWith("notes/plan draft.md");
    expect(open).not.toHaveBeenCalled();
    expect(followLinkWithPopupFallback).not.toHaveBeenCalled();
  });

  it.each(["", "#top", "?query=only"])("does not open an empty or in-page target (%j)", (href) => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    setupEditHooks();
    const { container } = renderViewer("content");

    expect(clickLink(container, {}, href)).toBe(false);

    expect(open).not.toHaveBeenCalled();
    expect(openFile).not.toHaveBeenCalled();
  });
});

// ── Truncated-file guard ─────────────────────────────────────────────────────

describe("MarkdownRichTextViewer truncated guard", () => {
  it("drops to read-only and shows a banner when the file is truncated", () => {
    // Even with edit permission, a truncated buffer must not be editable —
    // saving it would overwrite the unsent remainder of the file.
    setupEditHooks();
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn() } });

    renderViewer("# partial content", true);

    // Banner explains why editing is disabled.
    expect(screen.getByText(/too large to load fully/)).toBeDefined();
    // canEdit is forced false → the read-only Copy overlay appears instead of
    // the editing toolbar, proving the editor is no longer editable.
    expect(screen.getByTitle("Copy")).toBeDefined();
  });

  it("stays editable (no truncated banner) when not truncated", () => {
    setupEditHooks();
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn() } });

    renderViewer("# full content", false);

    expect(screen.queryByText(/too large to load fully/)).toBeNull();
    // Edit mode → no read-only Copy overlay (toolbar handles copy).
    expect(screen.queryByTitle("Copy")).toBeNull();
  });
});
