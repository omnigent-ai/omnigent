// Shallow integration test for the auto-save WIRING in MonacoCodeEditor:
//   onChange (edit) → debounced save, blur → flush, unmount → flush,
//   ⌘S → single-flight flush, and runner-reconnect → flush.
//
// Like MarkdownRichTextViewer.integration.test.tsx, this exercises the REAL
// useMarkdownEditorSync + useAutoSave hooks. Monaco can't mount in jsdom, so
// @monaco-editor/react's Editor is mocked to invoke onMount with a thin fake
// editor and capture the onChange the component wires. The comment layer is
// mocked out (irrelevant to save wiring); only the write endpoint is mocked, to
// assert the PUT fires with the edited content.

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as FileContentModule from "@/hooks/useFileContent";

// Captured callbacks the component registers on the editor, so tests can drive
// edits / blur / ⌘S. Hoisted because the @monaco-editor/react mock factory
// (also hoisted) closes over them.
const h = vi.hoisted(() => ({
  onChange: null as ((value: string | undefined, ev: unknown) => void) | null,
  cmdS: null as (() => void) | null,
  blur: null as (() => void) | null,
  scrollTops: [] as number[],
  scroll: null as ((e: { scrollTop: number }) => void) | null,
  domNode: document.createElement("div"),
}));

// Minimal Monaco namespace: only the members handleMount touches.
const fakeMonaco = {
  editor: { EndOfLineSequence: { LF: 1, CRLF: 2 } },
  KeyMod: { CtrlCmd: 2048 },
  KeyCode: { KeyS: 49 },
};

interface FakeEditor {
  getValue: () => string;
  setValue: (v: string) => void;
  getModel: () => { setEOL: () => void };
  addCommand: (binding: number, handler: () => void) => void;
  onDidBlurEditorWidget: (handler: () => void) => { dispose: () => void };
  setScrollTop: (top: number) => void;
  onDidScrollChange: (handler: (e: { scrollTop: number }) => void) => { dispose: () => void };
  /** Real node so the restore can listen for the reader taking over scrolling. */
  getDomNode: () => HTMLElement;
  saveViewState: () => null;
  restoreViewState: () => void;
  getAction: () => { run: () => void };
  getContribution: () => null;
  /** Test-only: set getValue() without firing onChange (mirrors a user keystroke
   *  landing in the buffer; the test fires onChange separately). */
  setValueForTest: (v: string) => void;
}

function makeFakeEditor(initial: string): FakeEditor {
  let value = initial;
  return {
    getValue: () => value,
    // Real Monaco fires onDidChangeModelContent (→ onChange) on setValue; mirror
    // that so the component's setContentRef path is faithful.
    setValue: (v) => {
      value = v;
      h.onChange?.(v, { isFlush: true });
    },
    getModel: () => ({ setEOL: () => {} }),
    addCommand: (_binding, handler) => {
      h.cmdS = handler;
    },
    onDidBlurEditorWidget: (handler) => {
      h.blur = handler;
      return { dispose: () => {} };
    },
    setScrollTop: (top) => {
      h.scrollTops.push(top);
    },
    onDidScrollChange: (handler) => {
      h.scroll = handler;
      return { dispose: () => {} };
    },
    getDomNode: () => h.domNode,
    saveViewState: () => null,
    restoreViewState: () => {},
    getAction: () => ({ run: () => {} }),
    getContribution: () => null,
    setValueForTest: (v) => {
      value = v;
    },
  };
}

let fakeEditor: FakeEditor | null = null;

// Editor mock: stash onChange, then invoke onMount once from a passive effect
// (calling it during render would update the parent mid-render). Async factory
// so it can pull useEffect without referencing a top-level import.
vi.mock("@monaco-editor/react", async () => {
  const { useEffect } = await import("react");
  return {
    Editor: (props: {
      onMount?: (editor: unknown, monaco: unknown) => void;
      onChange?: (value: string | undefined, ev: unknown) => void;
    }) => {
      h.onChange = props.onChange ?? null;
      useEffect(() => {
        props.onMount?.(fakeEditor, fakeMonaco);
        // eslint-disable-next-line react-hooks/exhaustive-deps
      }, []);
      return null;
    },
  };
});

// Resolve the Shiki/Monaco setup so the inner component flips `ready` and
// renders the (mocked) Editor.
vi.mock("./monacoSetup", () => ({
  ensureMonacoReady: vi.fn(() => Promise.resolve()),
  ensureLanguage: vi.fn(() => Promise.resolve()),
  monacoLanguageId: vi.fn((lang: string) => lang),
  resolvedThemeToMonaco: vi.fn(() => "github-light"),
}));
// Comment layer is unrelated to save wiring and needs a large editor surface.
vi.mock("./useMonacoCommentLayer", () => ({ useMonacoCommentLayer: () => null }));
vi.mock("next-themes", () => ({ useTheme: () => ({ resolvedTheme: "light" }) }));
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: vi.fn().mockReturnValue(true) }));
vi.mock("@/hooks/useWriteFileContent", () => ({ useWriteFileContent: vi.fn() }));
// The pre-write conflict check GETs the live file before every save.
vi.mock("@/hooks/useFileContent", async (importOriginal) => ({
  ...(await importOriginal<typeof FileContentModule>()),
  fetchFileContent: vi.fn(),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));

import { CodeViewer } from "./CodeViewer";
import { claimFileDraft, clearFileDraft, rememberFileDraft } from "./fileEditorDrafts";
import * as monacoSetup from "./monacoSetup";
import { MonacoCodeEditor } from "./MonacoCodeEditor";
import { CONFLICT_CHECK_TIMEOUT_MS } from "./useEditorAutoSave";
import { getSavedScrollTop, saveScrollTop } from "./useScrollRestore";
import * as writeHook from "@/hooks/useWriteFileContent";
import * as runnerHook from "@/hooks/RunnerHealthProvider";
import { fetchFileContent, type FileContentResponse } from "@/hooks/useFileContent";

const PATH = "src/a.ts";
const OTHER_PATH = "src/other.ts";
const INITIAL = "const x = 1;\n";
const EDITED = "const x = 2;\n";

let mutateAsync: ReturnType<typeof vi.fn>;

function mockWrite(): void {
  mutateAsync = vi.fn().mockResolvedValue(undefined);
  vi.mocked(writeHook.useWriteFileContent).mockReturnValue({
    isPending: false,
    isError: false,
    reset: vi.fn(),
    mutateAsync,
  } as unknown as ReturnType<typeof writeHook.useWriteFileContent>);
}

function serverFile(content: string): FileContentResponse {
  return {
    object: "session.environment.filesystem.file_content",
    path: PATH,
    content_type: "text/typescript",
    encoding: "utf-8",
    content,
    bytes: content.length,
  };
}

// Fresh element each call so rerender() doesn't bail on an identical reference
// (the reconnect test relies on re-reading the runner-online mock).
function makeEditor(content: string = INITIAL, discardRef?: React.RefObject<(() => void) | null>) {
  return (
    <MonacoCodeEditor
      content={content}
      discardRef={discardRef}
      conversationId="conv_monaco_autosave"
      path={PATH}
      isSettled={true}
      comments={[]}
      activeSelection={null}
      onSetActiveSelection={() => {}}
    />
  );
}

// Render and flush the ready promise so <Editor> mounts and onMount fires.
async function renderMounted(el: React.ReactElement) {
  const utils = render(el);
  await act(async () => {});
  return utils;
}

// Drive a user edit: update the buffer, then fire the captured onChange.
async function fireEdit(value: string) {
  fakeEditor!.setValueForTest(value);
  await act(async () => {
    h.onChange?.(value, {});
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  fakeEditor = makeFakeEditor(INITIAL);
  h.onChange = null;
  h.cmdS = null;
  h.blur = null;
  h.scrollTops = [];
  h.scroll = null;
  h.domNode = document.createElement("div");
  mockWrite();
  vi.mocked(fetchFileContent).mockResolvedValue(serverFile(INITIAL));
  // Online → auto-save enabled.
  vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  for (const conversationId of ["conv_a", "conv_b", "conv_monaco_autosave"]) {
    clearFileDraft(conversationId, PATH);
    clearFileDraft(conversationId, OTHER_PATH);
  }
  vi.useRealTimers();
  vi.clearAllMocks();
  fakeEditor = null;
});

describe("CodeViewer session switching", () => {
  function viewer(conversationId: string, content = INITIAL) {
    return (
      <CodeViewer
        conversationId={conversationId}
        path={PATH}
        fileQuery={
          { data: serverFile(content) } as ReturnType<typeof FileContentModule.useFileContent>
        }
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
        panelOpen
        searchOpen={false}
        setSearchOpen={() => {}}
        searchInputRef={{ current: null }}
        viewMode="editor"
        markdownSourceFallback={false}
      />
    );
  }

  function sessionWrites() {
    const saveA = vi.fn().mockResolvedValue(undefined);
    const saveB = vi.fn().mockResolvedValue(undefined);
    vi.mocked(writeHook.useWriteFileContent).mockImplementation(
      (conversationId) =>
        ({
          isPending: false,
          isError: false,
          reset: vi.fn(),
          mutateAsync: conversationId === "conv_a" ? saveA : saveB,
        }) as unknown as ReturnType<typeof writeHook.useWriteFileContent>,
    );
    return { saveA, saveB };
  }

  it("saves pending edits to their original session when the same file is open", async () => {
    const { saveA, saveB } = sessionWrites();
    const { rerender } = await renderMounted(viewer("conv_a"));
    await fireEdit(EDITED);
    expect(saveA).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    await act(async () => vi.advanceTimersByTime(1000));

    expect(fakeEditor.getValue()).toBe(INITIAL);
    expect(saveB).not.toHaveBeenCalled();
    expect(saveA).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });
  });

  it("recovers an unreachable session's draft after switching away and back", async () => {
    const { saveA, saveB } = sessionWrites();
    vi.mocked(runnerHook.useSessionRunnerOnline).mockImplementation((id) => id !== "conv_a");
    vi.mocked(runnerHook.useSessionHostOnline).mockImplementation((id) => id !== "conv_a");
    const { rerender } = await renderMounted(viewer("conv_a"));
    await fireEdit(EDITED);
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    expect(fakeEditor.getValue()).toBe(INITIAL);
    expect(saveA).not.toHaveBeenCalled();
    expect(saveB).not.toHaveBeenCalled();

    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_a")));
    expect(fakeEditor.getValue()).toBe(EDITED);
    expect(screen.getByText(/Save your changes/)).toBeInTheDocument();

    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(true);
    await act(async () => rerender(viewer("conv_a")));
    expect(saveA).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });
    expect(saveB).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    fakeEditor = makeFakeEditor(EDITED);
    await act(async () => rerender(viewer("conv_a", EDITED)));
    expect(fakeEditor.getValue()).toBe(EDITED);
    expect(screen.queryByText(/Save your changes/)).toBeNull();
  });

  it("keeps an in-flight conflict check and write on the original session", async () => {
    const { saveA, saveB } = sessionWrites();
    let finishCheck!: (value: FileContentResponse) => void;
    vi.mocked(fetchFileContent).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishCheck = resolve;
        }),
    );
    const { rerender } = await renderMounted(viewer("conv_a"));
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    expect(fetchFileContent).toHaveBeenCalledWith("conv_a", PATH, expect.any(AbortSignal));
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    await act(async () => finishCheck(serverFile(INITIAL)));

    expect(saveB).not.toHaveBeenCalled();
    expect(saveA).toHaveBeenCalledWith({ path: PATH, content: EDITED });
  });

  it("recovers the draft without writing when an in-flight check finds a conflict", async () => {
    const { saveA, saveB } = sessionWrites();
    let finishCheck!: (value: FileContentResponse) => void;
    vi.mocked(fetchFileContent).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishCheck = resolve;
        }),
    );
    const { rerender } = await renderMounted(viewer("conv_a"));
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    const external = "const x = 3;\n";
    await act(async () => finishCheck(serverFile(external)));
    expect(saveA).not.toHaveBeenCalled();
    expect(saveB).not.toHaveBeenCalled();

    fakeEditor = makeFakeEditor(external);
    await act(async () => rerender(viewer("conv_a", external)));
    expect(fakeEditor.getValue()).toBe(EDITED);
    expect(screen.getByText(/modified externally/)).toBeInTheDocument();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Load latest" })));
    expect(fakeEditor.getValue()).toBe(external);
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    fakeEditor = makeFakeEditor(external);
    await act(async () => rerender(viewer("conv_a", external)));
    expect(fakeEditor.getValue()).toBe(external);
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("saves a recovered conflict only after Keep mine", async () => {
    const { saveA, saveB } = sessionWrites();
    const external = "const x = 3;\n";
    vi.mocked(fetchFileContent).mockResolvedValue(serverFile(external));
    const { rerender } = await renderMounted(viewer("conv_a"));
    await fireEdit(EDITED);
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    expect(saveA).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(external);
    await act(async () => rerender(viewer("conv_a", external)));
    expect(screen.getByText(/modified externally/)).toBeInTheDocument();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Keep mine" })));
    expect(saveA).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });
    expect(saveB).not.toHaveBeenCalled();
  });

  it("does not let an old check overwrite a draft reclaimed by a reopened editor", async () => {
    const { saveA, saveB } = sessionWrites();
    let finishCheck!: (value: FileContentResponse) => void;
    vi.mocked(fetchFileContent).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishCheck = resolve;
        }),
    );
    const { rerender } = await renderMounted(viewer("conv_a"));
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_b")));
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(viewer("conv_a")));
    expect(fakeEditor.getValue()).toBe(EDITED);
    await fireEdit(`${EDITED}// newer\n`);
    await act(async () => finishCheck(serverFile(INITIAL)));
    expect(saveA).not.toHaveBeenCalled();
    await act(async () => vi.advanceTimersByTime(1000));
    expect(saveA).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: `${EDITED}// newer\n` });
    expect(saveB).not.toHaveBeenCalled();
  });

  it("edits the new session after switching a clean same-path file", async () => {
    const { saveA, saveB } = sessionWrites();
    const { rerender } = await renderMounted(viewer("conv_a"));
    await act(async () => rerender(viewer("conv_b")));
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));

    expect(saveA).not.toHaveBeenCalled();
    expect(saveB).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });
  });
});

describe("MonacoCodeEditor auto-save wiring (integration)", () => {
  it("does not claim another file's draft when the outgoing editor mounts late", async () => {
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(false);
    vi.mocked(runnerHook.useSessionHostOnline).mockReturnValue(false);
    const otherBaseline = "const other = 1;\n";
    const otherDraft = "const other = 2;\n";
    rememberFileDraft("conv_monaco_autosave", OTHER_PATH, {
      content: otherDraft,
      baseline: otherBaseline,
      external: null,
    });
    let finishSetup!: () => void;
    vi.mocked(monacoSetup.ensureMonacoReady).mockReturnValueOnce(
      new Promise((resolve) => {
        finishSetup = () =>
          resolve({} as Awaited<ReturnType<typeof monacoSetup.ensureMonacoReady>>);
      }),
    );
    const editor = (path: string, content: string, isSettled: boolean) => (
      <MonacoCodeEditor
        content={content}
        conversationId="conv_monaco_autosave"
        path={path}
        isSettled={isSettled}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
      />
    );
    const { rerender } = render(editor(PATH, INITIAL, true));
    await act(async () => rerender(editor(OTHER_PATH, otherBaseline, false)));
    await act(async () => finishSetup());
    expect(fakeEditor!.getValue()).toBe(INITIAL);

    fakeEditor = makeFakeEditor(otherBaseline);
    await act(async () => rerender(editor(OTHER_PATH, otherBaseline, true)));
    expect(fakeEditor.getValue()).toBe(otherDraft);
    expect(claimFileDraft("conv_monaco_autosave", PATH)).toBeUndefined();
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("retains a dirty outgoing file under its original path while the next file loads", async () => {
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(false);
    vi.mocked(runnerHook.useSessionHostOnline).mockReturnValue(false);
    const otherBaseline = "const other = 1;\n";
    const editor = (path: string, content: string, isSettled: boolean) => (
      <MonacoCodeEditor
        content={content}
        conversationId="conv_monaco_autosave"
        path={path}
        isSettled={isSettled}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
      />
    );
    const { rerender } = await renderMounted(editor(PATH, INITIAL, true));
    await fireEdit(EDITED);
    await act(async () => rerender(editor(OTHER_PATH, otherBaseline, false)));
    await act(async () => vi.advanceTimersByTime(1000));
    expect(mutateAsync).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(otherBaseline);
    await act(async () => rerender(editor(OTHER_PATH, otherBaseline, true)));
    expect(fakeEditor.getValue()).toBe(otherBaseline);
    expect(claimFileDraft("conv_monaco_autosave", OTHER_PATH)).toBeUndefined();

    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => rerender(editor(PATH, INITIAL, true)));
    expect(fakeEditor.getValue()).toBe(EDITED);
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("debounced save fires after an edit (onChange → schedule → write)", async () => {
    await renderMounted(makeEditor());
    // onMount must have registered the ⌘S command and blur listener.
    expect(h.cmdS).not.toBeNull();
    expect(h.blur).not.toBeNull();

    await fireEdit(EDITED);
    // Still inside the debounce window — nothing written yet.
    expect(mutateAsync).not.toHaveBeenCalled();
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    // If this fails the onChange→schedule→runSave→handleSave chain is broken.
    expect(mutateAsync).toHaveBeenCalledWith({ path: PATH, content: EDITED });
    // Exactly one write — a debounce regression that fires per-keystroke (or
    // double-schedules) would push this above 1.
    expect(mutateAsync).toHaveBeenCalledTimes(1);
  });

  it("does NOT auto-save when a file is merely opened (no edit)", async () => {
    await renderMounted(makeEditor());
    // No onChange fired. Monaco's getValue is byte-stable, so opening a file
    // never produces a spurious dirty/normalisation write.
    await act(async () => {
      vi.advanceTimersByTime(2000);
    });
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("blur flushes the pending save before the debounce elapses", async () => {
    await renderMounted(makeEditor());
    await fireEdit(EDITED);
    expect(mutateAsync).not.toHaveBeenCalled();
    await act(async () => {
      h.blur!();
    });
    // Blur must flush immediately — a missing onDidBlurEditorWidget→flush wiring
    // would leave this uncalled until the timer fired.
    expect(mutateAsync).toHaveBeenCalledWith({ path: PATH, content: EDITED });
  });

  it("unmount flushes pending edits", async () => {
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      unmount();
    });
    // The unmount cleanup must flush so a file-switch mid-debounce isn't lost.
    // Reads latestContentRef (not the disposed editor), so it still has the text.
    expect(mutateAsync).toHaveBeenCalledWith({ path: PATH, content: EDITED });
  });

  it("recovers a pending edit after unmount while the workspace is unreachable", async () => {
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(false);
    vi.mocked(runnerHook.useSessionHostOnline).mockReturnValue(false);
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => unmount());
    expect(mutateAsync).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(INITIAL);
    await renderMounted(makeEditor());
    expect(fakeEditor.getValue()).toBe(EDITED);
  });

  it("retains the draft when the teardown conflict check fails", async () => {
    vi.mocked(fetchFileContent).mockRejectedValueOnce(new Error("offline"));
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => unmount());
    expect(mutateAsync).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(INITIAL);
    await renderMounted(makeEditor());
    expect(fakeEditor.getValue()).toBe(EDITED);
  });

  it("recovers newer edits after an in-flight write succeeds during unmount", async () => {
    let finishWrite!: () => void;
    mutateAsync.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishWrite = resolve;
        }),
    );
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    const newer = `${EDITED}// newer\n`;
    await fireEdit(newer);
    await act(async () => unmount());
    await act(async () => finishWrite());
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });

    vi.mocked(fetchFileContent).mockResolvedValue(serverFile(EDITED));
    fakeEditor = makeFakeEditor(EDITED);
    await renderMounted(makeEditor(EDITED));
    expect(fakeEditor.getValue()).toBe(newer);
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("keeps the saved baseline when newer edits remain before unmount", async () => {
    let finishWrite!: () => void;
    mutateAsync.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishWrite = resolve;
        }),
    );
    vi.mocked(fetchFileContent)
      .mockResolvedValueOnce(serverFile(INITIAL))
      .mockRejectedValueOnce(new Error("offline"));
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    const newer = `${EDITED}// newer\n`;
    await fireEdit(newer);
    await act(async () => finishWrite());
    await act(async () => unmount());

    fakeEditor = makeFakeEditor(EDITED);
    await renderMounted(makeEditor(EDITED));
    expect(fakeEditor.getValue()).toBe(newer);
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("retains edits when an in-flight write fails after unmount", async () => {
    let rejectWrite!: () => void;
    mutateAsync.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectWrite = () => reject(new Error("write failed"));
        }),
    );
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    await act(async () => unmount());
    await act(async () => rejectWrite());
    fakeEditor = makeFakeEditor(INITIAL);
    await renderMounted(makeEditor());
    expect(fakeEditor.getValue()).toBe(EDITED);
  });

  it("forgets a recovered draft when the user discards it", async () => {
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(false);
    vi.mocked(runnerHook.useSessionHostOnline).mockReturnValue(false);
    const discardRef = { current: null as (() => void) | null };
    const first = await renderMounted(makeEditor(INITIAL, discardRef));
    await fireEdit(EDITED);
    await act(async () => first.unmount());
    fakeEditor = makeFakeEditor(INITIAL);
    const second = await renderMounted(makeEditor(INITIAL, discardRef));
    expect(fakeEditor.getValue()).toBe(EDITED);
    expect(discardRef.current).not.toBeNull();
    await act(async () => discardRef.current?.());
    await act(async () => second.unmount());
    fakeEditor = makeFakeEditor(INITIAL);
    await renderMounted(makeEditor());
    expect(fakeEditor.getValue()).toBe(INITIAL);
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("does not write a discarded draft after its conflict check resolves", async () => {
    let finishCheck!: (value: FileContentResponse) => void;
    vi.mocked(fetchFileContent).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishCheck = resolve;
        }),
    );
    const discardRef = { current: null as (() => void) | null };
    await renderMounted(makeEditor(INITIAL, discardRef));
    await fireEdit(EDITED);
    await act(async () => vi.advanceTimersByTime(1000));
    fakeEditor = makeFakeEditor(INITIAL);
    await act(async () => discardRef.current?.());
    const newer = "const x = 4;\n";
    await fireEdit(newer);
    await act(async () => finishCheck(serverFile(INITIAL)));
    expect(mutateAsync).not.toHaveBeenCalled();
    await act(async () => vi.advanceTimersByTime(1000));
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: newer });
  });

  it("retains a draft on unmount when the conflict check finds another writer's edit", async () => {
    const external = "external change";
    vi.mocked(fetchFileContent).mockResolvedValue(serverFile(external));
    const { unmount } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => unmount());
    expect(mutateAsync).not.toHaveBeenCalled();
    fakeEditor = makeFakeEditor(external);
    await renderMounted(makeEditor(external));
    expect(fakeEditor.getValue()).toBe(EDITED);
    expect(screen.getByText(/modified externally/)).toBeInTheDocument();
  });

  it("manual ⌘S coalesces with an in-flight auto-save (single-flight, no overlapping PUT)", async () => {
    // A manual save must route through the same single-flight engine as
    // auto-save: with a write already in flight it must NOT start a second
    // concurrent PUT. Calling the writer directly from the ⌘S command would.
    let resolveWrite!: () => void;
    const writePromise = new Promise<void>((r) => {
      resolveWrite = r;
    });
    let calls = 0;
    vi.mocked(writeHook.useWriteFileContent).mockReturnValue({
      isPending: false,
      isError: false,
      reset: vi.fn(),
      mutateAsync: vi.fn(() => {
        calls++;
        return writePromise;
      }),
    } as unknown as ReturnType<typeof writeHook.useWriteFileContent>);

    await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    }); // auto-save now in flight
    expect(calls).toBe(1);

    // Manual ⌘S while the auto-save PUT is still unresolved.
    await act(async () => {
      h.cmdS!();
    });
    // Single-flight coalesced it — still one write. A direct call → 2.
    expect(calls).toBe(1);

    // Settle: baseline now equals the saved content, so no trailing resave.
    await act(async () => {
      resolveWrite();
      await writePromise;
    });
    expect(calls).toBe(1);
  });

  it("keeps edits typed during a save when another writer's update arrives", async () => {
    let resolveWrite!: () => void;
    mutateAsync.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          resolveWrite = resolve;
        }),
    );
    const { rerender } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    // Typed while the save is in flight; its own debounce hasn't fired yet.
    await fireEdit(EDITED + "// newer\n");
    await act(async () => resolveWrite());
    await act(async () => rerender(makeEditor("const y = 3;\n")));

    expect(fakeEditor!.getValue()).toBe(EDITED + "// newer\n");
    expect(screen.getByText(/modified externally/)).toBeInTheDocument();
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    // Unresolved conflict: auto-save waits for Keep mine / Load latest.
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });
  });

  it("raises the conflict instead of saving over another writer's change", async () => {
    vi.mocked(fetchFileContent).mockResolvedValue(serverFile("const y = 3;\n"));
    await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });

    expect(mutateAsync).not.toHaveBeenCalled();
    expect(fakeEditor!.getValue()).toBe(EDITED);
    expect(screen.getByText(/modified externally/)).toBeInTheDocument();
  });

  it("skips the write when the buffer is clean again after the conflict check", async () => {
    let answerCheck!: (file: FileContentResponse) => void;
    vi.mocked(fetchFileContent).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answerCheck = resolve;
        }),
    );
    await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    // Undone while the check is in flight; the server meanwhile has newer text,
    // which the next refresh (not this possibly older response) applies.
    await fireEdit(INITIAL);
    await act(async () => answerCheck(serverFile("const y = 3;\n")));

    expect(mutateAsync).not.toHaveBeenCalled();
    expect(fakeEditor!.getValue()).toBe(INITIAL);
  });

  it("starts the save over when a refresh lands during the conflict check", async () => {
    let answerCheck!: (file: FileContentResponse) => void;
    vi.mocked(fetchFileContent).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answerCheck = resolve;
        }),
    );
    const { rerender } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    // Undone, a refresh applies newer text in place, then the user types again.
    await fireEdit(INITIAL);
    await act(async () => rerender(makeEditor("const y = 3;\n")));
    expect(fakeEditor!.getValue()).toBe("const y = 3;\n");
    await fireEdit("const y = 3;\n// mine\n");
    vi.mocked(fetchFileContent).mockResolvedValue(serverFile("const y = 3;\n"));
    // The check answers with content from before the refresh.
    await act(async () => answerCheck(serverFile(INITIAL)));

    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({
      path: PATH,
      content: "const y = 3;\n// mine\n",
    });
    expect(screen.queryByText(/modified externally/)).toBeNull();
  });

  it("saves anyway when the conflict check stalls", async () => {
    vi.mocked(fetchFileContent).mockImplementationOnce(
      (_conversationId, _path, signal) =>
        new Promise((_, reject) => {
          signal!.addEventListener("abort", () => reject(new Error("aborted")));
        }),
    );
    await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(mutateAsync).not.toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(CONFLICT_CHECK_TIMEOUT_MS);
    });
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({ path: PATH, content: EDITED });
  });

  it("flushes accumulated edits when the runner reconnects", async () => {
    // Runner down, no host to serve the workspace → auto-save suppressed.
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(false);
    vi.mocked(runnerHook.useSessionHostOnline).mockReturnValue(null);
    const { rerender } = await renderMounted(makeEditor());
    await fireEdit(EDITED);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    // Dirty, but offline → the scheduled save bails (enabled=false).
    expect(mutateAsync).not.toHaveBeenCalled();

    // Runner reconnects → the re-enable effect flushes the queued edit.
    vi.mocked(runnerHook.useSessionRunnerOnline).mockReturnValue(true);
    await act(async () => {
      rerender(makeEditor());
    });
    expect(mutateAsync).toHaveBeenCalledWith({ path: PATH, content: EDITED });
  });
});

// Monaco scrolls internally, so the viewer drives the shared scroll cache from
// the editor's own scroll events rather than the DOM restore hook.
describe("MonacoCodeEditor scroll position persistence", () => {
  const KEY = `viewer:conv_monaco_autosave:${PATH}`;

  it("restores the saved offset on mount", async () => {
    saveScrollTop(KEY, 320);
    await renderMounted(makeEditor());
    expect(h.scrollTops).toContain(320);
  });

  it("records the editor's offset as the user scrolls", async () => {
    saveScrollTop(KEY, 0);
    await renderMounted(makeEditor());
    expect(h.scroll).not.toBeNull();
    h.scroll?.({ scrollTop: 210 });
    expect(getSavedScrollTop(KEY)).toBe(210);
  });

  it("keeps offsets separate per file", async () => {
    saveScrollTop(KEY, 320);
    saveScrollTop("viewer:conv_monaco_autosave:src/other.ts", 15);
    await renderMounted(makeEditor());
    // Reaching the restored offset ends the restore, so later scrolls persist.
    h.scroll?.({ scrollTop: 320 });
    h.scroll?.({ scrollTop: 44 });
    expect(getSavedScrollTop(KEY)).toBe(44);
    expect(getSavedScrollTop("viewer:conv_monaco_autosave:src/other.ts")).toBe(15);
  });

  it("does not let the mount-time clamp overwrite the saved offset", async () => {
    saveScrollTop(KEY, 320);
    await renderMounted(makeEditor());
    h.scrollTops = [];

    // Not laid out yet: Monaco clamps to 0 and reports it. Persisting that would
    // destroy the reader's position, so the target is re-asserted instead.
    h.scroll?.({ scrollTop: 0 });
    expect(getSavedScrollTop(KEY)).toBe(320);
    expect(h.scrollTops).toContain(320);

    // Once the editor can hold the offset, saving resumes.
    h.scroll?.({ scrollTop: 320 });
    h.scroll?.({ scrollTop: 90 });
    expect(getSavedScrollTop(KEY)).toBe(90);
  });

  it("stops re-asserting when the reader scrolls during the restore", async () => {
    saveScrollTop(KEY, 320);
    await renderMounted(makeEditor());

    h.domNode.dispatchEvent(new Event("wheel"));
    h.scroll?.({ scrollTop: 10 });
    expect(getSavedScrollTop(KEY)).toBe(10);
  });
});
