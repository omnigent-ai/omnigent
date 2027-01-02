// Unit tests for the WebSocket attach path builder and the closed
// bridge overlay.
//
// The production TerminalView component creates xterm + a real
// WebSocket bridge. These tests mock that bridge and drive its state
// callback directly, while still pinning the pure URL builder contract
// the server cares about.

import type * as TerminalSessionModule from "./TerminalSession";
import type * as TerminalsModule from "@/lib/terminals";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode, act, useMemo, useState, type ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { resetDesktopHostIdForTests } from "@/lib/desktopHostId";
import { resetTerminalLocalPathsForTests } from "@/lib/terminalLocalPaths";
import { FileViewerContext, type OpenFileOptions } from "@/shell/FileViewerContext";
import { ShellCommandDraftContext } from "@/shell/ShellCommandContext";
import { toast } from "sonner";
import { prefetchSessionHostChain } from "@/hooks/useSession";
import { setSessionHostResolver } from "@/lib/identity";
import * as host from "@/lib/host";
import { clientRoutingKey } from "@/lib/routingKey";
import {
  clearHostKeyless,
  isHostKeyless,
  markHostKeyless,
  setSessionHost,
} from "@/lib/sessionHost";
import { lastTerminalInputAt, resetTerminalInputTimes } from "@/lib/terminalInputTimes";
import { resolveInitialAttachUrl, setTerminalLaunching, watchDirectUpgrade } from "@/lib/terminals";
import {
  readTerminalClipboardPreference,
  writeTerminalClipboardPreference,
} from "@/lib/terminalClipboardPreferences";
import type { ConnectionState } from "./TerminalSession";
import type { TerminalFilePathLinks } from "./TerminalLinkProvider";
import { LONG_PRESS_MS } from "./terminalExtraKeysModel";
import {
  TerminalView,
  RECONNECT_BACKOFF_MS,
  RECONNECT_STABLE_MS,
  buildAttachPath,
} from "./TerminalView";

const clipboardMock = vi.hoisted(() => ({
  copyText: vi.fn<(text: string) => Promise<void>>(),
}));

vi.mock("@/lib/clipboard", () => ({ copyText: clipboardMock.copyText }));

const sendTerminalFileMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/terminalFilesApi", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  sendTerminalFile: sendTerminalFileMock,
}));

vi.mock("@/lib/terminals", async (importOriginal) => {
  const real = await importOriginal<typeof TerminalsModule>();
  return {
    ...real,
    resolveInitialAttachUrl: vi.fn(real.resolveInitialAttachUrl),
    watchDirectUpgrade: vi.fn(real.watchDirectUpgrade),
  };
});

function FileViewerHarness({
  openFile,
}: {
  openFile: (path: string, options?: OpenFileOptions) => void;
}) {
  const value = useMemo(
    () => ({
      openFile,
      openGithubTab: () => {},
      isChangedPath: () => false,
      conversationId: "conv_abc",
      workspaceRoot: "/home/u/ws",
      workspaceHome: "/home/u",
    }),
    [openFile],
  );
  return (
    <FileViewerContext.Provider value={value}>
      <TerminalView sessionId="conv_abc" terminalId="terminal_codex_main" />
    </FileViewerContext.Provider>
  );
}

const terminalSessionMock = vi.hoisted(() => ({
  instances: [] as {
    url: string;
    container: HTMLDivElement;
    clipboardEnabled: boolean;
    focusOnConnect: boolean;
    adaptCodexPalette: boolean;
    onClipboardRequest?: (text: string, copyEvent?: ClipboardEvent) => void;
    onFileLink?: (uri: string) => boolean;
    filePathLinks?: TerminalFilePathLinks;
    onState: (state: ConnectionState) => void;
    onActivity?: () => void;
    onInput?: () => void;
    dispose: ReturnType<typeof vi.fn>;
    setTheme: ReturnType<typeof vi.fn>;
    setClipboardEnabled: ReturnType<typeof vi.fn>;
    focus: ReturnType<typeof vi.fn>;
    sendUserInput: ReturnType<typeof vi.fn>;
    setInputTransform: ReturnType<typeof vi.fn>;
    pasteCommand: ReturnType<typeof vi.fn>;
    sendTouchKey: ReturnType<typeof vi.fn>;
    armCtrl: ReturnType<typeof vi.fn>;
    find: ReturnType<typeof vi.fn>;
    clearFind: ReturnType<typeof vi.fn>;
    findResults: ((results: { index: number; count: number }) => void) | null;
  }[],
}));

vi.mock("./TerminalSession", async (importOriginal) => ({
  // Keep the real module (isUnexpectedTerminalClose and friends) —
  // only the session class itself is replaced.
  ...(await importOriginal<typeof TerminalSessionModule>()),
  TerminalSession: class {
    dispose = vi.fn();
    setTheme = vi.fn();
    setClipboardEnabled = vi.fn();
    focus = vi.fn();
    sendUserInput = vi.fn();
    setInputTransform = vi.fn();
    applicationCursorKeys = () => false;
    pasteCommand = vi.fn((_text: string, onResult: (error: string | null) => void) => {
      onResult(null);
      return vi.fn();
    });
    sendTouchKey = vi.fn();
    armCtrl = vi.fn();
    find = vi.fn();
    clearFind = vi.fn();
    onFindResults = vi.fn((listener: (results: { index: number; count: number }) => void) => {
      const instance = terminalSessionMock.instances.find((entry) => entry.find === this.find);
      if (instance) instance.findResults = listener;
      return () => {
        if (instance?.findResults === listener) instance.findResults = null;
      };
    });

    constructor(
      container: HTMLDivElement,
      url: string,
      onState: (state: ConnectionState) => void,
      _isDark?: boolean,
      onActivity?: () => void,
      onInput?: () => void,
      clipboardEnabled = true,
      onClipboardRequest?: (text: string, copyEvent?: ClipboardEvent) => void,
      focusOnConnect = true,
      adaptCodexPalette = false,
      onFileLink?: (uri: string) => boolean,
      _surfaceColors?: unknown,
      filePathLinks?: TerminalFilePathLinks,
    ) {
      terminalSessionMock.instances.push({
        url,
        container,
        clipboardEnabled,
        focusOnConnect,
        adaptCodexPalette,
        onClipboardRequest,
        onFileLink,
        filePathLinks,
        onState,
        onActivity,
        onInput,
        dispose: this.dispose,
        setTheme: this.setTheme,
        setClipboardEnabled: this.setClipboardEnabled,
        focus: this.focus,
        sendUserInput: this.sendUserInput,
        setInputTransform: this.setInputTransform,
        pasteCommand: this.pasteCommand,
        sendTouchKey: this.sendTouchKey,
        armCtrl: this.armCtrl,
        find: this.find,
        clearFind: this.clearFind,
        findResults: null,
      });
    }
  },
}));

beforeEach(() => {
  localStorage.clear();
  act(() => toast.dismiss());
  render(<Toaster visibleToasts={100} />);
  terminalSessionMock.instances = [];
  resetTerminalInputTimes();
  clipboardMock.copyText.mockReset().mockResolvedValue(undefined);
  vi.mocked(resolveInitialAttachUrl).mockReset();
  vi.mocked(watchDirectUpgrade).mockReset();
});

afterEach(() => {
  act(() => toast.dismiss());
  cleanup();
  delete (window as unknown as Record<string, unknown>).omnigentNative;
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  setSessionHost("conv_abc", null);
});

/** Per-query matchMedia stub: only `(pointer: coarse)` reads `coarse`, live-changeable. */
function stubCoarsePointer(initial: boolean) {
  const listeners = new Set<(ev: { matches: boolean }) => void>();
  let coarse = initial;
  vi.spyOn(window, "matchMedia").mockImplementation(
    (query: string) =>
      ({
        get matches() {
          return query.includes("pointer: coarse") ? coarse : false;
        },
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: (_t: string, fn: (ev: { matches: boolean }) => void) => {
          if (query.includes("pointer: coarse")) listeners.add(fn);
        },
        removeEventListener: (_t: string, fn: (ev: { matches: boolean }) => void) => {
          listeners.delete(fn);
        },
        dispatchEvent: () => false,
      }) as unknown as MediaQueryList,
  );
  return (next: boolean) => {
    coarse = next;
    for (const fn of listeners) fn({ matches: next });
  };
}

describe("extra-keys row", () => {
  it("renders the row on a coarse pointer, wired to the live session's sendUserInput", async () => {
    stubCoarsePointer(true);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const row = screen.getByTestId("terminal-extra-keys");
    expect(within(row).getAllByRole("button")).toHaveLength(14);

    // A tapped key goes out through sendUserInput (one frame), never term.input.
    const esc = within(row).getByRole("button", { name: "Escape" });
    fireEvent.pointerDown(esc, { pointerId: 1, button: 0, isPrimary: true });
    fireEvent.pointerUp(esc, { pointerId: 1, button: 0, isPrimary: true });
    expect(terminalSessionMock.instances[0].sendUserInput).toHaveBeenCalledWith("\x1b");
  });

  it("does not render the row on a fine pointer (desktop DOM unchanged)", async () => {
    stubCoarsePointer(false);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(screen.queryByTestId("terminal-extra-keys")).toBeNull();
  });

  it("renders the row on a fine pointer inside a native shell", async () => {
    stubCoarsePointer(false);
    (window as unknown as Record<string, unknown>).omnigentNative = { kind: "ios" };
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(screen.getByTestId("terminal-extra-keys")).toBeInTheDocument();
  });

  it("hides the row for a read-only attach even on touch, so nothing can be sent", async () => {
    stubCoarsePointer(true);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" readOnly />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(screen.queryByTestId("terminal-extra-keys")).toBeNull();
  });

  it("removes the row live when the pointer turns fine", async () => {
    const setCoarse = stubCoarsePointer(true);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(screen.getByTestId("terminal-extra-keys")).toBeInTheDocument();
    act(() => setCoarse(false));
    expect(screen.queryByTestId("terminal-extra-keys")).toBeNull();
  });

  it("installs the locked modifier transform on the session and re-applies it on re-dial", async () => {
    // WHY: a locked Ctrl must survive an automatic reconnect — the fresh
    // session is handed the row's current transform at attach time.
    stubCoarsePointer(true);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const first = terminalSessionMock.instances[0];
    expect(first.setInputTransform).toHaveBeenLastCalledWith(null);

    // Hold Ctrl past the long-press threshold (real timers: the reconnect
    // backoff below runs on them too) so it locks rather than arms.
    const ctrl = screen.getByRole("button", { name: "Control" });
    fireEvent.pointerDown(ctrl, { pointerId: 1, button: 0, isPrimary: true });
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, LONG_PRESS_MS + 50);
      });
    });
    fireEvent.pointerUp(ctrl, { pointerId: 1, button: 0, isPrimary: true });
    expect(ctrl).toHaveAttribute("data-modifier-state", "locked");
    const installed = first.setInputTransform.mock.calls.at(-1)?.[0];
    expect(installed).toBeTypeOf("function");
    expect(first.focus).toHaveBeenCalled();

    // Transport drop → automatic re-dial creates a second session, which
    // must start with the same transform installed.
    act(() => {
      first.onState({ kind: "connected" });
    });
    act(() => {
      first.onState({ kind: "closed", reason: "", code: 1006 });
    });
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2), {
      timeout: RECONNECT_BACKOFF_MS[0] + 2_000,
    });
    const second = terminalSessionMock.instances[1];
    expect(second.setInputTransform).toHaveBeenCalledWith(installed);
    expect(screen.getByRole("button", { name: "Control" })).toHaveAttribute(
      "data-modifier-state",
      "locked",
    );
  });
});

describe("buildAttachPath", () => {
  it("addresses the terminal by resource id under /v1/sessions/.../resources/terminals", () => {
    expect(buildAttachPath("conv_abc", "terminal_bash_s1", false)).toBe(
      "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach",
    );
  });

  it("omits ?read_only when the flag is false (common case)", () => {
    expect(buildAttachPath("conv_abc", "terminal_bash_s1", false).includes("?")).toBe(false);
  });

  it("appends ?read_only=true when requested", () => {
    expect(buildAttachPath("conv_abc", "terminal_bash_s1", true)).toBe(
      "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach?read_only=true",
    );
  });

  it("appends ?omnigent_slice_key=host_id for host-sharded routing", () => {
    expect(buildAttachPath("conv_abc", "terminal_bash_s1", false, "host_123")).toBe(
      "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach?omnigent_slice_key=host_123",
    );
  });

  it("appends ?await_launch=true for a terminal whose create is in flight", () => {
    expect(buildAttachPath("conv_abc", "terminal_bash_s1", false, undefined, true)).toBe(
      "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach?await_launch=true",
    );
  });

  it("combines read_only and slice-key params", () => {
    const path = buildAttachPath("conv_abc", "terminal_bash_s1", true, "host_789");
    expect(path).toContain("read_only=true");
    expect(path).toContain("omnigent_slice_key=host_789");
  });

  it("omits ?omnigent_slice_key when no hostId is provided", () => {
    const path = buildAttachPath("conv_abc", "terminal_bash_s1", false);
    expect(path.includes("omnigent_slice_key")).toBe(false);
  });

  it("url-encodes the session and terminal ids", () => {
    const path = buildAttachPath("conv with space", "terminal/odd:id", false);
    expect(path).toContain("/v1/sessions/conv%20with%20space/");
    expect(path).toContain("/resources/terminals/terminal%2Fodd%3Aid/attach");
  });

  it("does not embed user-facing display names in the path", () => {
    // Resource-addressed routing was chosen specifically to keep
    // user-derived names (which can contain slashes / reserved
    // chars) out of the path. Pin that contract.
    const path = buildAttachPath("conv_abc", "terminal_bash_s1", false);
    expect(path).not.toContain("terminal_name=");
    expect(path).not.toContain("session_key=");
  });

  it("emits a path that starts at root (not a relative URL)", () => {
    // Caller composes the full URL with window.location.host;
    // a leading slash is required for that concatenation to be
    // correct against any page origin.
    expect(buildAttachPath("conv_abc", "terminal_bash_s1", false).startsWith("/")).toBe(true);
  });
});

describe("control-mode terminal", () => {
  it.each([
    ["terminal_codex_main", true],
    ["terminal_claude_main", false],
    ["terminal_bash_s1", false],
  ])("adapts cached colors only for the Codex pane: %s", async (terminalId, expected) => {
    render(<TerminalView sessionId="conv_abc" terminalId={terminalId} readOnly />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(terminalSessionMock.instances[0].adaptCodexPalette).toBe(expected);
  });

  it("disables clipboard bridging for read-only attaches", async () => {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" readOnly />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(terminalSessionMock.instances[0].clipboardEnabled).toBe(false);
  });

  it("re-dials an attach refused during its launch once the create succeeds", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    setTerminalLaunching("terminal_zsh_u-retry1", "attach");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-retry1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    // An older runner (or a launch past the server's wait) refuses the early attach.
    act(() =>
      terminalSessionMock.instances[0].onState({ kind: "closed", code: 4404, reason: "not found" }),
    );
    expect(screen.getByText("Starting shell…")).toBeTruthy();

    act(() => setTerminalLaunching("terminal_zsh_u-retry1", null));

    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    expect(terminalSessionMock.instances[1].url).not.toContain("await_launch");
  });

  it("re-dials an early attach that failed while the runner was being rebound", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    setTerminalLaunching("terminal_zsh_u-rebind1", "attach");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-rebind1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    // No runner pinned yet: the relay closes with an internal error (4500).
    act(() =>
      terminalSessionMock.instances[0].onState({
        kind: "closed",
        code: 4500,
        reason: "runner attach factory failed",
      }),
    );
    expect(screen.getByText("Starting shell…")).toBeTruthy();
    act(() => setTerminalLaunching("terminal_zsh_u-rebind1", null));

    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    expect(terminalSessionMock.instances[1].url).not.toContain("await_launch");
  });

  it("re-dials when the refusal arrives after the create already succeeded", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    setTerminalLaunching("terminal_zsh_u-retry2", "attach");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-retry2" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    // The create's response lands first, then the early attach's 4404.
    act(() => setTerminalLaunching("terminal_zsh_u-retry2", null));
    act(() =>
      terminalSessionMock.instances[0].onState({ kind: "closed", code: 4404, reason: "not found" }),
    );

    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    expect(terminalSessionMock.instances[1].url).not.toContain("await_launch");
    // The re-dial is a plain attach: a second refusal stays closed.
    act(() =>
      terminalSessionMock.instances[1].onState({ kind: "closed", code: 4404, reason: "not found" }),
    );
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(2);
  });

  it("keeps a 4404 outside a launch closed, and a live attach untouched when its launch ends", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-gone1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    act(() =>
      terminalSessionMock.instances[0].onState({ kind: "closed", code: 4404, reason: "not found" }),
    );
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(screen.queryByText("Starting shell…")).toBeNull();
    cleanup();
    terminalSessionMock.instances = [];

    setTerminalLaunching("terminal_zsh_u-live1", "attach");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-live1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    act(() => terminalSessionMock.instances[0].onState({ kind: "connected" }));
    act(() => setTerminalLaunching("terminal_zsh_u-live1", null));
    await act(async () => {});

    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(terminalSessionMock.instances[0].dispose).not.toHaveBeenCalled();

    // A deliberate detach after the launch is not a launch refusal.
    act(() =>
      terminalSessionMock.instances[0].onState({ kind: "closed", code: 4405, reason: "detached" }),
    );
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
  });

  it("notes the user's typing for the shell it went to, and still tells the caller", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    const first = vi.fn();
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_zsh_s1" onInput={first} />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    // Types into a session's own input callback, the latest by default; returns when it typed.
    const typed = (instance = terminalSessionMock.instances.at(-1)!) => {
      const at = performance.now();
      act(() => instance.onInput?.());
      return at;
    };

    // The session's own input callback notes the time and calls the caller's handler.
    let at = typed();
    expect(lastTerminalInputAt("conv_abc", "terminal_zsh_s1")).toBeGreaterThanOrEqual(at);
    expect(first).toHaveBeenCalledOnce();

    // A new handler takes over without a new attach, and the note still happens.
    const second = vi.fn();
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_s1" onInput={second} />);
    expect(terminalSessionMock.instances).toHaveLength(1);
    resetTerminalInputTimes();
    at = typed();
    expect(second).toHaveBeenCalledOnce();
    expect(first).toHaveBeenCalledOnce();
    expect(lastTerminalInputAt("conv_abc", "terminal_zsh_s1")).toBeGreaterThanOrEqual(at);

    // Without a handler, typing is still noted.
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_s1" />);
    resetTerminalInputTimes();
    at = typed();
    expect(lastTerminalInputAt("conv_abc", "terminal_zsh_s1")).toBeGreaterThanOrEqual(at);

    // Another terminal, then another session: typing is noted for the one shown, not the old.
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s2" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    resetTerminalInputTimes();
    at = typed();
    expect(lastTerminalInputAt("conv_abc", "terminal_bash_s2")).toBeGreaterThanOrEqual(at);
    expect(lastTerminalInputAt("conv_abc", "terminal_zsh_s1")).toBe(-Infinity);
    // Input the old session still delivers is noted for its own shell.
    resetTerminalInputTimes();
    at = typed(terminalSessionMock.instances[0]);
    expect(lastTerminalInputAt("conv_abc", "terminal_zsh_s1")).toBeGreaterThanOrEqual(at);
    expect(lastTerminalInputAt("conv_abc", "terminal_bash_s2")).toBe(-Infinity);
    rerender(<TerminalView sessionId="conv_other" terminalId="terminal_bash_s2" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(3));
    resetTerminalInputTimes();
    at = typed();
    expect(lastTerminalInputAt("conv_other", "terminal_bash_s2")).toBeGreaterThanOrEqual(at);
    expect(lastTerminalInputAt("conv_abc", "terminal_bash_s2")).toBe(-Infinity);
  });

  it("does not re-dial a launch-time attach that already reached its shell", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    setTerminalLaunching("terminal_zsh_u-used1", "attach");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-used1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    act(() => terminalSessionMock.instances[0].onState({ kind: "connected" }));
    // Output arrived: the attach reached the live shell.
    act(() => terminalSessionMock.instances[0].onActivity?.());
    act(() => setTerminalLaunching("terminal_zsh_u-used1", null));

    act(() =>
      terminalSessionMock.instances[0].onState({ kind: "closed", code: 4500, reason: "bridge" }),
    );
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
  });

  it("holds a new shell's attach until its create returns when the runner may be waking", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    setTerminalLaunching("terminal_zsh_u-wait1", "wait");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-wait1" />);

    expect(screen.getByText("Starting shell…")).toBeTruthy();
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(0);

    act(() => setTerminalLaunching("terminal_zsh_u-wait1", null));

    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(terminalSessionMock.instances[0].url).not.toContain("await_launch");
  });

  it("attaches at once with await_launch when the runner is online", async () => {
    vi.mocked(resolveInitialAttachUrl).mockImplementation(async (_direct, relay) => relay);
    setTerminalLaunching("terminal_zsh_u-now1", "attach");
    try {
      render(<TerminalView sessionId="conv_abc" terminalId="terminal_zsh_u-now1" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      expect(terminalSessionMock.instances[0].url).toContain("await_launch=true");
    } finally {
      setTerminalLaunching("terminal_zsh_u-now1", null);
    }
  });

  it("opens an OSC 8 workspace file citation in the FileViewer", async () => {
    const openFile = vi.fn();
    render(<FileViewerHarness openFile={openFile} />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    expect(
      terminalSessionMock.instances[0].onFileLink?.("file:///home/u/ws/src/app.ts#L42-L50"),
    ).toBe(true);
    expect(openFile).toHaveBeenCalledWith("src/app.ts", { line: 42, endLine: 50 });
  });

  it("links a printed path once the session's files confirm it, and opens it", async () => {
    const client = new QueryClient();
    client.setQueryData(["workspace-dir-listing", "conv_abc", "src"], {
      files: [
        { path: "src/app.ts", type: "file" },
        { path: "src/lib", type: "directory" },
      ],
      truncated: false,
    });
    const openFile = vi.fn();
    render(
      <QueryClientProvider client={client}>
        <FileViewerHarness openFile={openFile} />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const links = terminalSessionMock.instances[0].filePathLinks!;

    const target = await links.resolve("/home/u/ws/src/app.ts:42");
    expect(target).toEqual({ path: "src/app.ts", line: 42 });
    expect(await links.resolve("src/missing.ts")).toBeNull();
    expect(await links.resolve("src/lib")).toBeNull();
    expect(await links.resolve("/etc/hosts")).toBeNull();

    links.open(target!);
    expect(openFile).toHaveBeenCalledWith("src/app.ts", { line: 42 });
  });

  it("leaves printed paths plain without a query client", async () => {
    render(<FileViewerHarness openFile={vi.fn()} />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    expect(await terminalSessionMock.instances[0].filePathLinks!.resolve("src/app.ts")).toBeNull();
  });
});

describe("terminal clipboard", () => {
  async function renderClipboardView() {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    return terminalSessionMock.instances[0];
  }

  async function requestClipboard(
    text: string,
    terminalIndex = 0,
    copyEvent?: ClipboardEvent,
  ): Promise<void> {
    act(() => terminalSessionMock.instances[terminalIndex].onClipboardRequest?.(text, copyEvent));
    // Sonner publishes toast updates on the next event-loop turn.
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
  }

  async function copySelection(text: string, terminalIndex = 0) {
    const setData = vi.fn();
    const event = new Event("copy", { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(event, "clipboardData", { value: { setData } });
    await requestClipboard(text, terminalIndex, event);
    return { event, setData };
  }

  function visibleClipboardConsent(): HTMLElement | null {
    return screen.queryByTestId("terminal-clipboard-consent");
  }

  function clickConsentButton(name: string): void {
    const prompt = visibleClipboardConsent();
    expect(prompt).not.toBeNull();
    fireEvent.click(within(prompt!).getByRole("button", { name }));
  }

  function uncheckRemember(): void {
    fireEvent.click(screen.getByRole("checkbox", { name: "Remember my choice" }));
  }

  async function allowForThisTerminal(): Promise<void> {
    uncheckRemember();
    clickConsentButton("Allow for this session");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
  }

  async function requestClipboardConsent(text: string, terminalIndex = 0): Promise<HTMLElement> {
    await requestClipboard(text, terminalIndex);
    await waitFor(() => expect(visibleClipboardConsent()).not.toBeNull());
    return visibleClipboardConsent()!;
  }

  it("requires consent before the first terminal clipboard write", async () => {
    const terminal = await renderClipboardView();

    const prompt = await requestClipboardConsent("copied text");

    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(prompt).not.toBeNull();
    expect(screen.getAllByText("Allow copying from terminals?").length).toBeGreaterThan(0);
    expect(prompt).toHaveTextContent("Your selection hasn’t been copied yet.");
    expect(prompt).toHaveTextContent(
      "Allowing copying also lets terminal programs silently replace your clipboard with text or commands you didn’t intend to paste.",
    );
    expect(within(prompt).getByRole("checkbox", { name: "Remember my choice" })).toBeChecked();
    expect(prompt).toHaveTextContent("Change this in Settings → General.");
    expect(prompt).not.toHaveTextContent("On this server, in this browser or app.");
    clickConsentButton("Copy once");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledWith("copied text"));
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(terminal.focus).toHaveBeenCalled();
    expect(readTerminalClipboardPreference()).toBe("ask");

    await requestClipboardConsent("next text");
    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
  });

  it("asks before copying browser selections and Copy once does not grant future copies", async () => {
    await renderClipboardView();
    const first = await copySelection("browser selection");

    expect(first.setData).not.toHaveBeenCalled();
    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(visibleClipboardConsent()).toBeInTheDocument();
    clickConsentButton("Copy once");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(clipboardMock.copyText).toHaveBeenCalledWith("browser selection");

    const next = await copySelection("next browser selection");
    expect(next.setData).not.toHaveBeenCalled();
    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(readTerminalClipboardPreference()).toBe("ask");
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
  });

  it("uses the native copy event for allowed selections without requiring the async clipboard API", async () => {
    writeTerminalClipboardPreference("allow");
    await renderClipboardView();

    const copied = await copySelection("selected text");

    expect(copied.setData).toHaveBeenCalledWith("text/plain", "selected text");
    expect(copied.event.defaultPrevented).toBe(true);
    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(visibleClipboardConsent()).toBeNull();
  });

  it("blocks browser selection copies and explains how to re-enable them", async () => {
    writeTerminalClipboardPreference("block");
    await renderClipboardView();

    const copied = await copySelection("blocked text");

    expect(copied.setData).not.toHaveBeenCalled();
    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(visibleClipboardConsent()).toBeNull();
    expect(screen.getByText("Copying from this terminal is blocked.")).toBeInTheDocument();
    expect(screen.getByText("Change this in Settings → General.")).toBeInTheDocument();
  });

  it.each(["ask", "block"] as const)(
    "revokes selection copying in a mounted terminal when Settings changes to %s",
    async (decision) => {
      writeTerminalClipboardPreference("allow");
      await renderClipboardView();
      const before = await copySelection("allowed text");
      expect(before.setData).toHaveBeenCalledWith("text/plain", "allowed text");

      act(() => writeTerminalClipboardPreference(decision));
      const after = await copySelection("after revocation");

      expect(after.setData).not.toHaveBeenCalled();
      expect(clipboardMock.copyText).not.toHaveBeenCalled();
      expect(terminalSessionMock.instances).toHaveLength(1);
      if (decision === "ask") expect(visibleClipboardConsent()).toBeInTheDocument();
      else expect(visibleClipboardConsent()).toBeNull();
    },
  );

  it.each(["succeeds", "needs a retry"] as const)(
    "orders a newer selection after an in-flight program copy when copying %s",
    async (outcome) => {
      writeTerminalClipboardPreference("allow");
      await renderClipboardView();
      let finishOldCopy: (() => void) | undefined;
      clipboardMock.copyText.mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            finishOldCopy = resolve;
          }),
      );
      await requestClipboard("older program copy");
      if (outcome === "needs a retry") {
        clipboardMock.copyText.mockRejectedValueOnce(new Error("browser needs a gesture"));
      }
      const newer = await copySelection("newer browser selection");

      expect(newer.setData).not.toHaveBeenCalled();
      expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
      await act(async () => finishOldCopy?.());
      expect(clipboardMock.copyText.mock.calls).toEqual([
        ["older program copy"],
        ["newer browser selection"],
      ]);
      if (outcome === "needs a retry") {
        await waitFor(() =>
          expect(visibleClipboardConsent()).toHaveTextContent("Copy needs a click"),
        );
        clickConsentButton("Copy now");
        await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(3));
        expect(clipboardMock.copyText).toHaveBeenLastCalledWith("newer browser selection");
        await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
        expect(readTerminalClipboardPreference()).toBe("allow");
      }
    },
  );

  it("lets a native selection copy satisfy a pending browser retry", async () => {
    writeTerminalClipboardPreference("allow");
    await renderClipboardView();
    clipboardMock.copyText.mockRejectedValueOnce(new Error("browser needs a gesture"));
    await requestClipboard("program selection");
    await waitFor(() => expect(visibleClipboardConsent()).toHaveTextContent("Copy needs a click"));

    const copied = await copySelection("explicit browser selection");

    expect(copied.setData).toHaveBeenCalledWith("text/plain", "explicit browser selection");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
    expect(readTerminalClipboardPreference()).toBe("allow");
  });

  it.each(["visibility", "preference", "terminal", "remount"] as const)(
    "serializes a newer selection behind an in-flight write across a %s change",
    async (transition) => {
      writeTerminalClipboardPreference("allow");
      const view = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      let clipboard = "before copying";
      let finishOldCopy: (() => void) | undefined;
      clipboardMock.copyText
        .mockImplementation(async (text) => {
          clipboard = text;
        })
        .mockImplementationOnce(
          (text) =>
            new Promise<void>((resolve) => {
              finishOldCopy = () => {
                clipboard = text;
                resolve();
              };
            }),
        );
      await requestClipboard("older program text");
      try {
        if (transition === "visibility") {
          view.rerender(
            <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />,
          );
          view.rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
        } else if (transition === "preference") {
          act(() => writeTerminalClipboardPreference("ask"));
          act(() => writeTerminalClipboardPreference("allow"));
        } else if (transition === "terminal") {
          view.rerender(<TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />);
          await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
        } else {
          view.unmount();
          render(<TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />);
          await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
        }
        const newer = await copySelection(
          "newer selection",
          terminalSessionMock.instances.length - 1,
        );
        expect(newer.setData).not.toHaveBeenCalled();
        expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
        expect(clipboard).toBe("before copying");
      } finally {
        await act(async () => finishOldCopy?.());
      }
      expect(clipboardMock.copyText.mock.calls).toEqual([
        ["older program text"],
        ["newer selection"],
      ]);
      expect(clipboard).toBe("newer selection");
      expect(visibleClipboardConsent()).toBeNull();
    },
  );

  it.each(["ask", "allow", "block"] as const)(
    "honors %s for explicit selections in read-only terminals without allowing program writes",
    async (decision) => {
      writeTerminalClipboardPreference(decision);
      render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" readOnly />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      await requestClipboard("program request from read-only terminal");
      expect(clipboardMock.copyText).not.toHaveBeenCalled();
      expect(visibleClipboardConsent()).toBeNull();

      const copied = await copySelection("explicit read-only selection");

      if (decision === "allow") {
        expect(copied.setData).toHaveBeenCalledWith("text/plain", "explicit read-only selection");
      } else {
        expect(copied.setData).not.toHaveBeenCalled();
      }
      if (decision === "ask") {
        expect(visibleClipboardConsent()).toBeInTheDocument();
        clickConsentButton("Copy once");
        await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
        expect(clipboardMock.copyText).toHaveBeenCalledWith("explicit read-only selection");
      } else {
        expect(visibleClipboardConsent()).toBeNull();
        expect(clipboardMock.copyText).not.toHaveBeenCalled();
      }
    },
  );

  it("does not copy selections from an inactive terminal", async () => {
    writeTerminalClipboardPreference("allow");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    const copied = await copySelection("hidden selection");

    expect(copied.setData).not.toHaveBeenCalled();
    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(visibleClipboardConsent()).toBeNull();
  });

  it("allows automatic copies for the rest of the mounted terminal session", async () => {
    await renderClipboardView();
    await requestClipboardConsent("first text");

    await allowForThisTerminal();
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledWith("first text"));

    await requestClipboard("second text");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenLastCalledWith("second text"));
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
  });

  it.each(["allow", "block"] as const)(
    "remembers %s across conversations, terminals, and remounts",
    async (decision) => {
      const view = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      await requestClipboardConsent("first text");
      clickConsentButton(decision === "allow" ? "Allow copying" : "Block");

      expect(readTerminalClipboardPreference()).toBe(decision);
      await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
      if (decision === "allow") {
        await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));
        expect(clipboardMock.copyText).toHaveBeenLastCalledWith("first text");
      }

      view.rerender(<TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
      await requestClipboard("second text", 1);
      expect(visibleClipboardConsent()).toBeNull();
      if (decision === "allow") {
        await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
      }

      view.unmount();
      render(<TerminalView sessionId="conv_third" terminalId="terminal_bash_s3" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(3));
      await requestClipboard("third text", 2);
      expect(visibleClipboardConsent()).toBeNull();
      if (decision === "allow") {
        await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(3));
        expect(clipboardMock.copyText).toHaveBeenLastCalledWith("third text");
      } else {
        expect(clipboardMock.copyText).not.toHaveBeenCalled();
      }
    },
  );

  it("updates an already-mounted terminal after another terminal remembers Allow", async () => {
    render(
      <>
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
        <TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />
      </>,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    await requestClipboardConsent("first text");
    clickConsentButton("Allow copying");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    await requestClipboard("other terminal", 1);
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("other terminal");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
  });

  it.each(["allow", "block"] as const)(
    "a remembered %s overrides an earlier opposite terminal-only choice",
    async (decision) => {
      render(
        <>
          <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
          <TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />
        </>,
      );
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
      await requestClipboardConsent("terminal-only choice");
      uncheckRemember();
      clickConsentButton(decision === "allow" ? "Block" : "Allow for this session");
      await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
      expect(readTerminalClipboardPreference()).toBe("ask");

      const before = await copySelection("before the remembered choice");
      if (decision === "allow") expect(before.setData).not.toHaveBeenCalled();
      else
        expect(before.setData).toHaveBeenCalledWith("text/plain", "before the remembered choice");

      await requestClipboardConsent("choice in another terminal", 1);
      expect(screen.getByRole("checkbox", { name: "Remember my choice" })).toBeChecked();
      clickConsentButton(decision === "allow" ? "Allow copying" : "Block");
      await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
      expect(readTerminalClipboardPreference()).toBe(decision);
      clipboardMock.copyText.mockClear();

      const after = await copySelection("after the remembered choice");
      await requestClipboard("program copy after the remembered choice");

      if (decision === "allow") {
        expect(after.setData).toHaveBeenCalledWith("text/plain", "after the remembered choice");
        expect(clipboardMock.copyText).toHaveBeenCalledWith(
          "program copy after the remembered choice",
        );
      } else {
        expect(after.setData).not.toHaveBeenCalled();
        expect(clipboardMock.copyText).not.toHaveBeenCalled();
      }
      expect(visibleClipboardConsent()).toBeNull();
      expect(terminalSessionMock.instances).toHaveLength(2);
    },
  );

  it("keeps another terminal's pending program text available after remembered Allow", async () => {
    render(
      <>
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
        <TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />
      </>,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    const firstPrompt = await requestClipboardConsent("first terminal text");
    await requestClipboard("second terminal text", 1);
    await waitFor(() =>
      expect(screen.getAllByTestId("terminal-clipboard-consent")).toHaveLength(2),
    );
    const secondPrompt = screen
      .getAllByTestId("terminal-clipboard-consent")
      .find((prompt) => prompt !== firstPrompt)!;

    fireEvent.click(within(firstPrompt).getByRole("button", { name: "Allow copying" }));
    await waitFor(() => expect(firstPrompt).not.toBeInTheDocument());
    await waitFor(() => expect(secondPrompt).toHaveTextContent("Finish copying terminal text"));
    expect(secondPrompt).toHaveTextContent("The requested text hasn’t been copied yet.");
    expect(within(secondPrompt).queryByRole("checkbox")).not.toBeInTheDocument();
    expect(clipboardMock.copyText.mock.calls).toEqual([["first terminal text"]]);

    fireEvent.click(within(secondPrompt).getByRole("button", { name: "Copy now" }));
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("second terminal text");
    await waitFor(() => expect(secondPrompt).not.toBeInTheDocument());
    expect(readTerminalClipboardPreference()).toBe("allow");
  });

  it("replaces a pending shared-grant selection when the user copies newer text", async () => {
    await renderClipboardView();
    await requestClipboardConsent("older selection");
    act(() => writeTerminalClipboardPreference("allow"));
    await waitFor(() =>
      expect(visibleClipboardConsent()).toHaveTextContent("Finish copying terminal text"),
    );
    expect(clipboardMock.copyText).not.toHaveBeenCalled();

    await requestClipboard("newer selection");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(clipboardMock.copyText.mock.calls).toEqual([["newer selection"]]);
  });

  it.each(["ask", "block"] as const)(
    "discards a pending shared-grant selection after revocation to %s",
    async (decision) => {
      await renderClipboardView();
      await requestClipboardConsent("pending selection");
      act(() => writeTerminalClipboardPreference("allow"));
      await waitFor(() =>
        expect(visibleClipboardConsent()).toHaveTextContent("Finish copying terminal text"),
      );

      act(() => writeTerminalClipboardPreference(decision));
      await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
      expect(clipboardMock.copyText).not.toHaveBeenCalled();
      await requestClipboard("selection after revocation");
      expect(clipboardMock.copyText).not.toHaveBeenCalled();
      if (decision === "ask") expect(visibleClipboardConsent()).toBeInTheDocument();
      else expect(visibleClipboardConsent()).toBeNull();
    },
  );

  it("keeps concurrent terminal prompts and their pending copies independent", async () => {
    render(
      <>
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
        <TerminalView sessionId="conv_next" terminalId="terminal_bash_s2" />
      </>,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    const firstPrompt = await requestClipboardConsent("first terminal text");
    fireEvent.click(within(firstPrompt).getByRole("checkbox"));

    await requestClipboard("second terminal text", 1);
    await waitFor(() =>
      expect(screen.getAllByTestId("terminal-clipboard-consent")).toHaveLength(2),
    );
    const secondPrompt = screen
      .getAllByTestId("terminal-clipboard-consent")
      .find((prompt) => prompt !== firstPrompt)!;
    expect(within(firstPrompt).getByRole("checkbox")).not.toBeChecked();
    expect(within(secondPrompt).getByRole("checkbox")).toBeChecked();
    expect(firstPrompt.closest("[data-sonner-toast]")).not.toBe(
      secondPrompt.closest("[data-sonner-toast]"),
    );

    await requestClipboard("newest first terminal text");
    expect(screen.getAllByTestId("terminal-clipboard-consent")).toHaveLength(2);
    expect(within(firstPrompt).getByRole("checkbox")).not.toBeChecked();
    expect(within(secondPrompt).getByRole("checkbox")).toBeChecked();
    expect(clipboardMock.copyText).not.toHaveBeenCalled();

    fireEvent.click(within(firstPrompt).getByRole("button", { name: "Allow for this session" }));
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("newest first terminal text");
    await waitFor(() => expect(firstPrompt).not.toBeInTheDocument());
    expect(secondPrompt).toBeInTheDocument();
    expect(within(secondPrompt).getByRole("checkbox")).toBeChecked();
    expect(readTerminalClipboardPreference()).toBe("ask");

    fireEvent.click(within(secondPrompt).getByRole("button", { name: "Copy once" }));
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("second terminal text");
    await waitFor(() => expect(secondPrompt).not.toBeInTheDocument());
    expect(readTerminalClipboardPreference()).toBe("ask");

    await requestClipboard("first terminal remains allowed");
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(3);
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("first terminal remains allowed");
    await requestClipboard("second terminal still asks", 1);
    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).toBeChecked();
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(3);
  });

  it("preserves an unchecked Remember choice when newer text replaces the request", async () => {
    const terminal = await renderClipboardView();
    const input = document.createElement("input");
    terminal.container.appendChild(input);
    input.focus();
    const prompt = await requestClipboardConsent("older text");

    expect(input).toHaveFocus();
    expect(screen.getByTestId("terminal-view")).not.toContainElement(prompt);
    expect(prompt.closest("[data-sonner-toaster]")).toHaveAttribute("data-x-position", "right");
    expect(prompt.closest("[data-sonner-toaster]")).toHaveAttribute("data-y-position", "bottom");
    expect(prompt).toHaveAttribute("role", "region");
    uncheckRemember();
    // Click before Sonner's asynchronous update publishes the new callback.
    act(() => terminal.onClipboardRequest?.("newest text"));
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    clickConsentButton("Allow for this session");

    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));
    expect(clipboardMock.copyText).toHaveBeenCalledWith("newest text");
    expect(readTerminalClipboardPreference()).toBe("ask");
  });

  it("makes an exiting prompt inert while a different terminal asks for consent", async () => {
    const view = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const oldPrompt = await requestClipboardConsent("old terminal text");
    const oldAllow = within(oldPrompt).getByRole("button", { name: "Allow copying" });
    const oldDismiss = within(oldPrompt).getByRole("button", { name: "Dismiss clipboard request" });

    view.rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s2" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    await requestClipboard("new terminal text", 1);
    await waitFor(() =>
      expect(screen.getAllByTestId("terminal-clipboard-consent")).toHaveLength(2),
    );
    const newPrompt = screen
      .getAllByTestId("terminal-clipboard-consent")
      .find((prompt) => prompt !== oldPrompt)!;

    // Sonner keeps the old controls in the DOM during their exit animation.
    expect(oldPrompt).toBeInTheDocument();
    fireEvent.click(oldAllow);
    fireEvent.click(oldDismiss);
    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(readTerminalClipboardPreference()).toBe("ask");
    expect(newPrompt).toBeInTheDocument();

    fireEvent.click(within(newPrompt).getByRole("button", { name: "Copy once" }));
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));
    expect(clipboardMock.copyText).toHaveBeenCalledWith("new terminal text");
    expect(readTerminalClipboardPreference()).toBe("ask");
    await waitFor(() =>
      expect(screen.queryAllByTestId("terminal-clipboard-consent")).toHaveLength(0),
    );
  });

  it("dismisses without granting permission or remembering a choice", async () => {
    await renderClipboardView();
    await requestClipboardConsent("dismissed text");
    clickConsentButton("Dismiss clipboard request");

    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(readTerminalClipboardPreference()).toBe("ask");
    await requestClipboardConsent("new text");
    expect(screen.getByRole("checkbox")).toBeChecked();
  });

  it("reports failed persistence and grants only the mounted terminal", async () => {
    const view = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    await requestClipboardConsent("first text");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage denied");
    });
    clickConsentButton("Allow copying");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));
    expect(readTerminalClipboardPreference()).toBe("ask");
    expect(await screen.findByText(/Couldn't remember your clipboard choice/)).toBeInTheDocument();

    await requestClipboard("second text");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    view.unmount();
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    await requestClipboard("after remount", 1);
    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(2);
  });

  it.each(["allow", "block"] as const)(
    "offers only terminal-scoped %s when the server identity is unavailable",
    async (decision) => {
      vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue(null);
      const view = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      const prompt = await requestClipboardConsent("first selection");
      const remember = within(prompt).getByRole("checkbox", { name: "Remember my choice" });
      expect(remember).toBeDisabled();
      expect(remember).not.toBeChecked();
      expect(prompt).toHaveTextContent("This connection can’t remember clipboard permissions.");

      clickConsentButton(decision === "allow" ? "Allow for this session" : "Block");
      await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
      expect(screen.queryByText(/Couldn't remember your clipboard choice/)).not.toBeInTheDocument();
      expect(readTerminalClipboardPreference()).toBe("ask");
      await requestClipboard("second selection");
      expect(clipboardMock.copyText).toHaveBeenCalledTimes(decision === "allow" ? 2 : 0);
      expect(visibleClipboardConsent()).toBeNull();

      view.unmount();
      render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
      await requestClipboardConsent("selection after remount", 1);
      expect(clipboardMock.copyText).toHaveBeenCalledTimes(decision === "allow" ? 2 : 0);
    },
  );

  it("does not retain a grant when the mounted view changes servers", async () => {
    const identity = vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue("server-one");
    writeTerminalClipboardPreference("allow");
    const view = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    await requestClipboard("trusted server");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    identity.mockReturnValue("server-two");
    view.rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    await requestClipboard("stale server callback");
    expect(visibleClipboardConsent()).toBeNull();
    await requestClipboard("untrusted server", 1);
    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
    expect(readTerminalClipboardPreference()).toBe("ask");
  });

  it.each([{ active: false }, { readOnly: true }])(
    "does not let remembered Allow bypass inactive or read-only guards: %j",
    async (props) => {
      writeTerminalClipboardPreference("allow");
      render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" {...props} />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      await requestClipboard("not eligible");

      expect(clipboardMock.copyText).not.toHaveBeenCalled();
      expect(visibleClipboardConsent()).toBeNull();
    },
  );

  it.each(["ask", "block"] as const)(
    "revokes mounted consent and queued copies when Settings changes to %s",
    async (decision) => {
      await renderClipboardView();
      await requestClipboardConsent("initial text");
      await allowForThisTerminal();
      await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

      let rejectInFlight: ((reason: Error) => void) | undefined;
      clipboardMock.copyText.mockImplementationOnce(
        () =>
          new Promise<void>((_resolve, reject) => {
            rejectInFlight = reject;
          }),
      );
      await requestClipboard("in flight");
      await requestClipboard("queued before revocation");
      act(() => writeTerminalClipboardPreference(decision));
      await act(async () => rejectInFlight?.(new Error("revoked")));

      expect(clipboardMock.copyText).toHaveBeenCalledTimes(2);
      expect(visibleClipboardConsent()).toBeNull();
      await requestClipboard("after revocation");
      expect(clipboardMock.copyText).toHaveBeenCalledTimes(2);
      if (decision === "ask") expect(visibleClipboardConsent()).toBeInTheDocument();
      else expect(visibleClipboardConsent()).toBeNull();
    },
  );

  it("revokes a remembered grant when another tab clears it", async () => {
    writeTerminalClipboardPreference("allow");
    await renderClipboardView();
    await requestClipboard("allowed");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    act(() => {
      localStorage.clear();
      window.dispatchEvent(new StorageEvent("storage", { key: null, storageArea: localStorage }));
    });
    await requestClipboardConsent("after reset in another tab");
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
  });

  it("resets clipboard consent when the view switches terminals", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    await requestClipboardConsent("first terminal");
    await allowForThisTerminal();
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    let rejectOldCopy: ((reason: Error) => void) | undefined;
    clipboardMock.copyText.mockImplementationOnce(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectOldCopy = reject;
        }),
    );
    await requestClipboard("pending old terminal");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    act(() => toast.dismiss());

    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s2" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    await act(async () => rejectOldCopy?.(new Error("old terminal closed")));
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(screen.queryByText("Couldn't copy terminal selection to the clipboard.")).toBeNull();

    await requestClipboard("second terminal", 1);
    await waitFor(() => expect(visibleClipboardConsent()).not.toBeNull());
    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(2);
  });

  it("discards an unanswered prompt while the terminal is hidden", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    await requestClipboardConsent("stale text");
    expect(visibleClipboardConsent()).toBeInTheDocument();

    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />);
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active />);
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());

    await requestClipboardConsent("fresh text");
    expect(visibleClipboardConsent()).toBeInTheDocument();
  });

  it("resets clipboard consent after a read-only permission transition", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    await requestClipboardConsent("initial text");
    await allowForThisTerminal();
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" readOnly />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(3));
    await requestClipboard("after read-only", 2);
    await waitFor(() => expect(visibleClipboardConsent()).not.toBeNull());

    expect(visibleClipboardConsent()).toBeInTheDocument();
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
  });

  it("suppresses stale clipboard completion after the terminal unmounts", async () => {
    const { unmount } = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    await requestClipboardConsent("initial text");
    await allowForThisTerminal();
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    let rejectInFlight: ((reason: Error) => void) | undefined;
    clipboardMock.copyText.mockImplementationOnce(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectInFlight = reject;
        }),
    );
    await requestClipboard("pending text");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    act(() => toast.dismiss());
    const terminal = terminalSessionMock.instances[0];

    unmount();
    await act(async () => rejectInFlight?.(new Error("unmounted")));

    expect(screen.queryByText("Couldn't copy terminal selection to the clipboard.")).toBeNull();
    expect(terminal.focus).toHaveBeenCalledTimes(1);
  });

  it("coalesces session-approved automatic copies to the newest pending text", async () => {
    await renderClipboardView();
    await requestClipboardConsent("initial text");
    await allowForThisTerminal();
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));

    let resolveInFlight: (() => void) | undefined;
    clipboardMock.copyText.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          resolveInFlight = resolve;
        }),
    );
    await requestClipboard("superseded text");
    await requestClipboard("newest text");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(2));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("superseded text");

    await act(async () => resolveInFlight?.());
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(3));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("newest text");
  });

  it("blocks clipboard requests for the rest of the mounted terminal session", async () => {
    await renderClipboardView();
    await requestClipboardConsent("blocked text");

    uncheckRemember();
    clickConsentButton("Block");
    await requestClipboard("still blocked");

    expect(clipboardMock.copyText).not.toHaveBeenCalled();
    expect(readTerminalClipboardPreference()).toBe("ask");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    expect(screen.getByText("Copying from this terminal is blocked.")).toBeInTheDocument();
    await requestClipboard("another blocked native copy");
    expect(screen.getAllByText("Copying from this terminal is blocked.")).toHaveLength(1);
  });

  it("keeps remembered consent when the browser requires a click to copy", async () => {
    await renderClipboardView();
    await requestClipboardConsent("first text");
    clickConsentButton("Allow copying");
    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());

    clipboardMock.copyText
      .mockRejectedValueOnce(new Error("permission denied"))
      .mockResolvedValueOnce(undefined);
    act(() => toast.dismiss());
    await requestClipboard("retry text");

    await waitFor(() => expect(visibleClipboardConsent()).toHaveTextContent("Copy needs a click"));
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(readTerminalClipboardPreference()).toBe("allow");
    clickConsentButton("Copy now");

    await waitFor(() => expect(clipboardMock.copyText).toHaveBeenCalledTimes(3));
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("retry text");
    expect(readTerminalClipboardPreference()).toBe("allow");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
  });

  it("keeps failed retries visible without retrying unsolicited writes", async () => {
    writeTerminalClipboardPreference("allow");
    await renderClipboardView();
    clipboardMock.copyText.mockRejectedValue(new Error("browser denied"));
    await requestClipboardConsent("first attempt");
    expect(visibleClipboardConsent()).toHaveTextContent("Copy needs a click");

    await requestClipboard("newer selection");
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(1);
    clickConsentButton("Copy now");
    await waitFor(() =>
      expect(visibleClipboardConsent()).toHaveTextContent(
        "Check your browser’s clipboard permissions",
      ),
    );
    expect(clipboardMock.copyText).toHaveBeenLastCalledWith("newer selection");
    expect(readTerminalClipboardPreference()).toBe("allow");

    clickConsentButton("Dismiss");
    await waitFor(() => expect(visibleClipboardConsent()).toBeNull());
    await requestClipboard("next selection");
    expect(clipboardMock.copyText).toHaveBeenCalledTimes(2);
    expect(visibleClipboardConsent()).toHaveTextContent("Copy needs a click");
  });
});

describe("shell command paste", () => {
  function DraftTerminal({
    active = true,
    readOnly = false,
    terminalId = "terminal_bash_s1",
  } = {}) {
    const [drafts, setDrafts] = useState<Record<string, string>>({
      "conv_abc:terminal_bash_s1": "printf hello\npwd",
    });
    const draftContext = useMemo(
      () => ({
        drafts,
        setDraft: (key: string, command: string | null) =>
          setDrafts((current) => {
            if (command !== null) return { ...current, [key]: command };
            const { [key]: _removedDraft, ...remainingDrafts } = current;
            return remainingDrafts;
          }),
      }),
      [drafts],
    );
    return (
      <ShellCommandDraftContext.Provider value={draftContext}>
        <TerminalView
          sessionId="conv_abc"
          terminalId={terminalId}
          active={active}
          readOnly={readOnly}
        />
      </ShellCommandDraftContext.Provider>
    );
  }

  it("pastes and runs once in the connected shell without adding another editor", async () => {
    render(<DraftTerminal />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const terminal = terminalSessionMock.instances[0];
    expect(terminal.focusOnConnect).toBe(true);
    expect(terminal.pasteCommand).not.toHaveBeenCalled();
    expect(screen.queryByRole("textbox", { name: "Shell command" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Run command" })).toBeNull();
    act(() => terminal.onState({ kind: "connected" }));
    expect(terminal.pasteCommand).toHaveBeenCalledExactlyOnceWith(
      "printf hello\npwd",
      expect.any(Function),
      { submit: true },
    );
    expect(terminal.focus).toHaveBeenCalledOnce();
    act(() => terminal.onState({ kind: "closed", code: 4405, reason: "detached" }));
    act(() => terminal.onState({ kind: "connected" }));
    expect(terminal.pasteCommand).toHaveBeenCalledOnce();
  });

  it("reports an unsupported paste without retrying on reconnect", async () => {
    render(<DraftTerminal />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const terminal = terminalSessionMock.instances[0];
    terminal.pasteCommand.mockImplementation((_text, onResult) => {
      onResult("This shell does not support multiline paste.");
      return vi.fn();
    });
    act(() => terminal.onState({ kind: "connected" }));
    expect(await screen.findByText("This shell does not support multiline paste.")).toBeVisible();
    act(() => terminal.onState({ kind: "closed", code: 4405, reason: "detached" }));
    act(() => terminal.onState({ kind: "connected" }));
    expect(terminal.pasteCommand).toHaveBeenCalledOnce();
  });

  it("cancels a paste waiting for shell readiness when the view closes", async () => {
    const { unmount } = render(<DraftTerminal />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const terminal = terminalSessionMock.instances[0];
    const cancel = vi.fn();
    terminal.pasteCommand.mockReturnValue(cancel);
    act(() => terminal.onState({ kind: "connected" }));
    unmount();
    expect(cancel).toHaveBeenCalledOnce();
  });

  it.each([{ active: false }, { readOnly: true }, { terminalId: "terminal_bash_other" }])(
    "does not paste on an ineligible surface: %j",
    async (props) => {
      render(<DraftTerminal {...props} />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      const terminal = terminalSessionMock.instances[0];
      act(() => terminal.onState({ kind: "connected" }));
      expect(terminal.pasteCommand).not.toHaveBeenCalled();
    },
  );
});

describe("find in terminal", () => {
  function stubPlatform(platform: "MacIntel" | "Linux x86_64") {
    vi.stubGlobal("navigator", { ...navigator, platform, userAgentData: undefined });
  }

  // A connected terminal with focus in it, as xterm's input textarea holds it.
  async function focusedTerminal(props: { active?: boolean; directAttachUrl?: string } = {}) {
    const view = render(
      <TooltipProvider>
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" {...props} />
      </TooltipProvider>,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const session = terminalSessionMock.instances[0]!;
    act(() => session.onState({ kind: "connected" }));
    const input = document.createElement("textarea");
    session.container.appendChild(input);
    input.focus();
    return { view, session, input };
  }

  const findBar = () => screen.queryByRole("search", { name: "Find in terminal" });

  afterEach(() => vi.unstubAllGlobals());

  it("opens on ⌘F, searches as you type, steps with Enter, and closes with Esc", async () => {
    stubPlatform("MacIntel");
    const { session, input } = await focusedTerminal();

    const key = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      input.dispatchEvent(key);
    });
    expect(key.defaultPrevented).toBe(true);
    const field = within(findBar()!).getByRole("textbox", { name: "Find in terminal" });
    expect(field).toHaveFocus();

    fireEvent.change(field, { target: { value: "build" } });
    expect(session.find).toHaveBeenLastCalledWith(
      "build",
      expect.objectContaining({ caseSensitive: false, regex: false, incremental: true }),
      "previous",
    );
    // An option toggle searches again in place, as typing does.
    fireEvent.click(within(findBar()!).getByRole("button", { name: "Match case" }));
    expect(session.find).toHaveBeenLastCalledWith(
      "build",
      expect.objectContaining({ caseSensitive: true, incremental: true }),
      "previous",
    );
    fireEvent.click(within(findBar()!).getByRole("button", { name: "Match case" }));
    act(() => session.findResults?.({ index: 2, count: 3 }));
    expect(screen.getByTestId("terminal-find-status")).toHaveTextContent("3 of 3");

    // Enter and Shift+Enter move to another match, so they don't search in place.
    const lastOptions = () => session.find.mock.calls.at(-1)![1] as { incremental?: boolean };
    fireEvent.keyDown(field, { key: "Enter" });
    expect(session.find).toHaveBeenLastCalledWith("build", expect.anything(), "next");
    expect(lastOptions().incremental).toBeUndefined();
    fireEvent.keyDown(field, { key: "Enter", shiftKey: true });
    expect(session.find).toHaveBeenLastCalledWith("build", expect.anything(), "previous");
    expect(lastOptions().incremental).toBeUndefined();

    fireEvent.click(within(findBar()!).getByRole("button", { name: "Use regular expression" }));
    fireEvent.change(field, { target: { value: "build (" } });
    expect(screen.getByTestId("terminal-find-status")).toHaveTextContent("Invalid expression");
    expect(session.find).not.toHaveBeenLastCalledWith("build (", expect.anything(), "previous");

    session.clearFind.mockClear();
    fireEvent.keyDown(field, { key: "Escape" });
    expect(findBar()).toBeNull();
    expect(session.clearFind).toHaveBeenCalled();
    expect(session.focus).toHaveBeenCalled();
  });

  // Opens find on a focused, connected terminal and searches for "build".
  async function searchingTerminal(props: { directAttachUrl?: string } = {}) {
    stubPlatform("MacIntel");
    const terminal = await focusedTerminal(props);
    act(() => {
      terminal.input.dispatchEvent(
        new KeyboardEvent("keydown", { key: "f", metaKey: true, bubbles: true, cancelable: true }),
      );
    });
    const field = within(findBar()!).getByRole("textbox", { name: "Find in terminal" });
    fireEvent.change(field, { target: { value: "build" } });
    expect(field).toHaveFocus();
    terminal.session.clearFind.mockClear();
    return { ...terminal, field };
  }

  it("closes and clears find when the connection drops, and the reconnect leaves it shut", async () => {
    const { session, input } = await searchingTerminal();

    act(() => session.onState({ kind: "closed", reason: "code 1006", code: 1006 }));
    expect(findBar()).toBeNull();
    expect(session.clearFind).toHaveBeenCalled();
    // The field is gone, and find hands the keyboard to nothing that's about to go away.
    expect(document.activeElement).toBe(document.body);
    expect(session.focus).not.toHaveBeenCalled();

    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2), {
      timeout: RECONNECT_BACKOFF_MS[0] + 1000,
    });
    const reconnected = terminalSessionMock.instances[1]!;
    act(() => reconnected.onState({ kind: "connected" }));
    expect(findBar()).toBeNull();
    expect(reconnected.find).not.toHaveBeenCalled();

    // ⌘F opens a fresh find on the reconnected terminal.
    reconnected.container.append(input);
    input.focus();
    act(() => {
      input.dispatchEvent(
        new KeyboardEvent("keydown", { key: "f", metaKey: true, bubbles: true, cancelable: true }),
      );
    });
    expect(within(findBar()!).getByRole("textbox", { name: "Find in terminal" })).toHaveValue("");
  });

  it("closes find when a new attach replaces a live one", async () => {
    let upgrade: ((upgraded: boolean) => void) | undefined;
    vi.mocked(resolveInitialAttachUrl).mockImplementationOnce(async (_direct, relay) => relay);
    vi.mocked(watchDirectUpgrade).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          upgrade = resolve;
        }),
    );
    const { session } = await searchingTerminal({
      directAttachUrl: "ws://127.0.0.1:54321/attach?token=t",
    });

    await act(async () => upgrade!(true));
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    expect(findBar()).toBeNull();
    expect(session.clearFind).toHaveBeenCalled();
    expect(terminalSessionMock.instances[1]!.find).not.toHaveBeenCalled();
  });

  it("leaves the session's find alone when the connection drops with find shut", async () => {
    stubPlatform("MacIntel");
    const { session } = await focusedTerminal();
    act(() => session.onState({ kind: "closed", reason: "code 1006", code: 1006 }));
    expect(session.clearFind).not.toHaveBeenCalled();
    expect(findBar()).toBeNull();
  });

  it("leaves focus where the user moved it when the connection drops", async () => {
    const { session } = await searchingTerminal();
    const composer = document.createElement("textarea");
    document.body.append(composer);
    composer.focus();

    act(() => session.onState({ kind: "closed", reason: "code 1006", code: 1006 }));
    expect(findBar()).toBeNull();
    expect(composer).toHaveFocus();
    expect(session.focus).not.toHaveBeenCalled();
    composer.remove();
  });

  it("claims the ⌘F the desktop menu replays at the window", async () => {
    stubPlatform("MacIntel");
    await focusedTerminal();
    const key = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(key);
    });
    expect(key.defaultPrevented).toBe(true);
    expect(findBar()).not.toBeNull();
  });

  it("leaves Ctrl+F to the shell off the Mac", async () => {
    stubPlatform("Linux x86_64");
    const { input } = await focusedTerminal();
    const key = new KeyboardEvent("keydown", {
      key: "f",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      input.dispatchEvent(key);
    });
    expect(key.defaultPrevented).toBe(false);
    expect(findBar()).toBeNull();
  });

  it("offers no find while the terminal is hidden", async () => {
    stubPlatform("MacIntel");
    const { input } = await focusedTerminal({ active: false });
    const key = new KeyboardEvent("keydown", {
      key: "f",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    act(() => {
      input.dispatchEvent(key);
    });
    expect(key.defaultPrevented).toBe(false);
    expect(findBar()).toBeNull();
  });
});

describe("hidden pre-warmed surface", () => {
  it("keeps one live session across an active flip and focuses on reveal", async () => {
    // Mount hidden (a pre-warmed attach behind the chat view): the
    // session dials immediately — that is the whole point of the
    // pre-warm — but must not take focus away from the composer.
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const inst = terminalSessionMock.instances[0];
    expect(inst.focus).not.toHaveBeenCalled();

    // Reveal: the SAME session is kept (no re-dial — a second instance
    // here means the flip reconnected the WebSocket) and focused, since
    // the WS-open auto-focus was a no-op while hidden.
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active />);
    await waitFor(() => expect(inst.focus).toHaveBeenCalledTimes(1));
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(inst.dispose).not.toHaveBeenCalled();

    // Hiding again neither disposes nor re-focuses.
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />);
    expect(inst.dispose).not.toHaveBeenCalled();
    expect(inst.focus).toHaveBeenCalledTimes(1);
  });

  it("toggles clipboard bridging when a warm surface is revealed", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const inst = terminalSessionMock.instances[0];
    expect(inst.clipboardEnabled).toBe(false);

    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active />);
    await waitFor(() => expect(inst.setClipboardEnabled).toHaveBeenCalledWith(true));
    expect(terminalSessionMock.instances).toHaveLength(1);
  });

  it("does not focus on a plain active mount (WS-open handles it)", async () => {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    // No reveal edge — the session's own WS-open focus owns this case;
    // an extra explicit call would steal focus on every reconnect.
    expect(terminalSessionMock.instances[0].focus).not.toHaveBeenCalled();
  });
});

describe("unmount", () => {
  const DIRECT_URL =
    "ws://127.0.0.1:54321/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach?token=t";

  it("disposes the live session so its WebSocket closes", async () => {
    const onStateChange = vi.fn();
    const { unmount } = render(
      <TerminalView
        sessionId="conv_abc"
        terminalId="terminal_bash_s1"
        onStateChange={onStateChange}
      />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    unmount();
    await act(async () => {});

    expect(terminalSessionMock.instances[0].dispose).toHaveBeenCalledTimes(1);
    expect(onStateChange).toHaveBeenLastCalledWith(null);
  });

  it.each([
    ["plain", (el: ReactElement) => el],
    ["StrictMode", (el: ReactElement) => <StrictMode>{el}</StrictMode>],
  ])("lets a same-id successor's state win over the outgoing null (%s)", async (_name, wrap) => {
    const onStateChange = vi.fn();
    const view = (conv: string) =>
      wrap(
        <div key={`${conv}:terminal_claude_main`}>
          <TerminalView
            sessionId={conv}
            terminalId="terminal_claude_main"
            onStateChange={onStateChange}
          />
        </div>,
      );
    const { rerender } = render(view("conv_a"));
    await act(async () => {});
    expect(onStateChange).toHaveBeenLastCalledWith({ kind: "connecting" });
    rerender(view("conv_b"));
    await act(async () => {});

    expect(onStateChange).toHaveBeenLastCalledWith({ kind: "connecting" });
  });

  it("does not dial when it unmounts while the initial URL is resolving", async () => {
    let resolveUrl: ((url: string) => void) | undefined;
    vi.mocked(resolveInitialAttachUrl).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveUrl = resolve;
        }),
    );
    const { unmount } = render(
      <TerminalView
        sessionId="conv_abc"
        terminalId="terminal_bash_s1"
        directAttachUrl={DIRECT_URL}
      />,
    );
    await waitFor(() => expect(resolveUrl).toBeDefined());
    unmount();
    await act(async () => resolveUrl!(DIRECT_URL));

    expect(terminalSessionMock.instances).toHaveLength(0);
  });

  it("keeps the upgrade watch live under StrictMode and aborts it on unmount", async () => {
    let upgradeSignal: AbortSignal | undefined;
    vi.mocked(resolveInitialAttachUrl).mockImplementationOnce(async (_direct, relay) => relay);
    vi.mocked(watchDirectUpgrade).mockImplementationOnce((_direct, signal) => {
      upgradeSignal = signal;
      return new Promise(() => {});
    });
    const { unmount } = render(
      <StrictMode>
        <TerminalView
          sessionId="conv_abc"
          terminalId="terminal_bash_s1"
          directAttachUrl={DIRECT_URL}
        />
      </StrictMode>,
    );
    await waitFor(() => expect(upgradeSignal).toBeDefined());
    expect(upgradeSignal!.aborted).toBe(false);
    unmount();
    await act(async () => {});

    expect(upgradeSignal!.aborted).toBe(true);
  });

  it("does not dial when it unmounts before the deferred attach runs", async () => {
    const { unmount } = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    unmount();
    await act(async () => {});

    expect(terminalSessionMock.instances).toHaveLength(0);
  });

  it("dials exactly once under StrictMode and keeps that session live", async () => {
    render(
      <StrictMode>
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
      </StrictMode>,
    );
    await act(async () => {});

    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(terminalSessionMock.instances[0].dispose).not.toHaveBeenCalled();
  });
});

describe("late direct-attach advert", () => {
  it("retires the outgoing session when the advert lands on a live terminal", async () => {
    // The runner's loopback advert reaches the client on a terminals
    // refetch — after the terminal has already dialed. That prop change
    // re-runs the attach ref for the SAME mount node (React 18 hands the
    // node back rather than remounting, and skips the ref's cleanup), so
    // the attach itself has to retire its predecessor. Without that,
    // xterm stacks a second instance inside one node — two helper
    // textareas, two renderers, two live bridges.
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />,
    );
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
    const relayed = terminalSessionMock.instances[0];

    rerender(
      <TerminalView
        sessionId="conv_abc"
        terminalId="terminal_bash_s1"
        directAttachUrl={
          "ws://127.0.0.1:54321/v1/sessions/conv_abc" +
          "/resources/terminals/terminal_bash_s1/attach?token=t"
        }
      />,
    );
    await act(async () => {});

    // Same node, so this is a re-attach rather than a remount — which is
    // exactly why the predecessor cannot be left running.
    const readvertised = terminalSessionMock.instances.at(-1)!;
    expect(readvertised).not.toBe(relayed);
    expect(readvertised.container).toBe(relayed.container);
    expect(relayed.dispose).toHaveBeenCalled();
  });
});

describe("closed bridge overlay", () => {
  it.each<ConnectionState>([
    { kind: "connecting" },
    { kind: "closed", reason: "not found", code: 4404 },
    { kind: "error" },
  ])(
    "redials a $kind bridge after external recovery and preserves an already connected pane",
    async (state) => {
      const props = { sessionId: "conv_abc", terminalId: "terminal_codex_main" };
      const { rerender } = render(<TerminalView {...props} resumeGeneration={0} />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
      const previous = terminalSessionMock.instances[0];
      act(() => previous.onState(state));

      rerender(<TerminalView {...props} resumeGeneration={1} />);
      await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
      // TerminalSession's real disposal is tested separately for idempotence.
      expect(previous.dispose).toHaveBeenCalled();
      const connected = terminalSessionMock.instances[1];
      act(() => connected.onState({ kind: "connected" }));
      rerender(<TerminalView {...props} resumeGeneration={2} />);
      await act(async () => {});
      expect(terminalSessionMock.instances).toHaveLength(2);
      expect(connected.dispose).not.toHaveBeenCalled();
    },
  );

  it("redials once when its resume callback also signals successful external recovery", async () => {
    const onResume = vi.fn().mockResolvedValue(undefined);
    const props = { sessionId: "conv_abc", terminalId: "terminal_codex_main", onResume };
    const { rerender } = render(<TerminalView {...props} resumeGeneration={0} />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    act(() => {
      terminalSessionMock.instances[0].onState({ kind: "closed", reason: "stopped", code: 4404 });
    });

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Resume session" })));
    expect(onResume).toHaveBeenCalledTimes(1);
    expect(terminalSessionMock.instances).toHaveLength(1);
    rerender(<TerminalView {...props} resumeGeneration={1} />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
  });

  it("renders a resume button beside the closed message and invokes the callback", async () => {
    const onResume = vi.fn().mockResolvedValue(undefined);
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" onResume={onResume} />);
    // One initial instance means the bridge mounted exactly once before the
    // closed state; zero would mean no terminal attached, two would mean a
    // duplicate WebSocket handshake before resume.
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    act(() => {
      terminalSessionMock.instances[0].onState({ kind: "closed", reason: "stopped", code: 4405 });
    });

    expect(screen.getByText("Bridge closed: stopped")).toBeInTheDocument();
    const button = screen.getByRole("button", { name: /^resume session$/i });
    expect(button).toBeEnabled();

    fireEvent.click(button);
    // Exactly one resume call proves the button is wired once; zero would
    // mean it is inert, while multiple calls would duplicate the server
    // relaunch request.
    await waitFor(() => expect(onResume).toHaveBeenCalledTimes(1));
    // One instance is the initial bridge; a second appears only after
    // successful resume, proving the xterm mount remounted to reconnect.
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
  });

  it("disables the resume button while resume is pending", async () => {
    render(
      <TerminalView
        sessionId="conv_abc"
        terminalId="terminal_bash_s1"
        onResume={vi.fn()}
        resumePending
      />,
    );
    // The pending-state assertion must run against the first bridge mount;
    // extra instances here would mean props alone caused an unwanted remount.
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    act(() => {
      terminalSessionMock.instances[0].onState({ kind: "closed", reason: "stopped", code: 4405 });
    });

    expect(screen.getByRole("button", { name: /^resuming/i })).toBeDisabled();
  });

  it("does not render a resume button when no action is provided", async () => {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    // Without an onResume prop the terminal still mounts once, but the closed
    // overlay must not invent its own resume action.
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    act(() => {
      terminalSessionMock.instances[0].onState({ kind: "closed", reason: "stopped", code: 4405 });
    });

    expect(screen.queryByRole("button", { name: /^resume session$/i })).toBeNull();
  });

  it("keeps the closed overlay visible and surfaces resume failures", async () => {
    const onResume = vi.fn().mockRejectedValue(new Error("host offline"));
    render(
      <TerminalView
        sessionId="conv_abc"
        terminalId="terminal_bash_s1"
        onResume={onResume}
        resumeGeneration={0}
      />,
    );
    // Start from exactly one bridge so the later length check proves failed
    // resume did not remount xterm.
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    act(() => {
      terminalSessionMock.instances[0].onState({ kind: "closed", reason: "stopped", code: 4405 });
    });
    fireEvent.click(screen.getByRole("button", { name: /^resume session$/i }));

    // The failing action still fires exactly once; zero would hide the
    // failure, while multiple calls would duplicate a bad resume request.
    await waitFor(() => expect(onResume).toHaveBeenCalledTimes(1));
    await screen.findByText("Couldn't resume session: host offline");
    // Failed resume must not remount xterm: the original closed bridge stays
    // visible so the user can retry after fixing the host.
    expect(terminalSessionMock.instances).toHaveLength(1);
  });

  it("names an offline sandbox in the resume action and its failures", async () => {
    const onResume = vi.fn().mockRejectedValue(new Error("launch failed"));
    render(
      <TerminalView
        sessionId="conv_abc"
        terminalId="terminal_bash_s1"
        onResume={onResume}
        resumeTarget="sandbox"
      />,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    act(() => {
      terminalSessionMock.instances[0].onState({ kind: "closed", reason: "stopped", code: 4405 });
    });
    fireEvent.click(screen.getByRole("button", { name: /^resume sandbox$/i }));

    await screen.findByText("Couldn't resume sandbox: launch failed");
  });
});

describe("status overlay stacking", () => {
  it("keeps the connecting overlay inside the terminal's own stacking context", async () => {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    const view = screen.getByTestId("terminal-view");
    expect(view).toHaveAttribute("data-state", "connecting");
    expect(within(view).getByText("Connecting…")).toBeInTheDocument();
    // Without `isolate`, the overlay's z-index resolves at the page level and
    // paints over dropdowns portaled to <body> at z-50 (the session menu).
    expect(view).toHaveClass("isolate");
  });
});

describe("automatic reconnect", () => {
  beforeEach(() => {
    // Fake only what the backoff scheduling touches; promises and
    // queueMicrotask (which the mount path uses) stay real so React
    // act() flushes them naturally.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  /** Mount the view and flush the deferred (microtask) session attach. */
  async function renderAndAttach(): Promise<void> {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await act(async () => {});
    // Exactly one bridge per mount — see the closed-overlay tests.
    expect(terminalSessionMock.instances).toHaveLength(1);
  }

  /** Drive a close on the newest session instance. */
  function closeNewest(code: number): void {
    act(() => {
      terminalSessionMock.instances.at(-1)!.onState({
        kind: "closed",
        reason: `code ${code}`,
        code,
      });
    });
  }

  /** Advance past a backoff delay and flush the remount microtask. */
  async function elapse(ms: number): Promise<void> {
    act(() => {
      vi.advanceTimersByTime(ms);
    });
    await act(async () => {});
  }

  it("re-dials after a transport-level close (1006) once the backoff elapses", async () => {
    await renderAndAttach();

    closeNewest(1006);

    // Recovery is presented as recovery: the overlay must show the
    // reconnecting spinner, not the dead-end "Bridge closed" message.
    expect(screen.getByTestId("terminal-reconnecting")).toBeInTheDocument();
    expect(screen.queryByText(/Bridge closed/)).toBeNull();

    await elapse(RECONNECT_BACKOFF_MS[0]);
    // A second instance proves the keyed mount remounted and re-dialed;
    // still 1 would mean the close was treated as final.
    expect(terminalSessionMock.instances).toHaveLength(2);
    // The dead session was torn down explicitly. React 18 ignores the
    // callback-ref cleanup, so a missing dispose here means every
    // retry leaks an xterm instance and its listeners.
    expect(terminalSessionMock.instances[0].dispose).toHaveBeenCalled();
  });

  it("retries a rollout routing miss with the same OSS host key", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    setSessionHost("conv_abc", "host_oss");
    await renderAndAttach();
    const firstUrl = terminalSessionMock.instances[0].url;
    expect(new URL(firstUrl).searchParams.get("omnigent_slice_key")).toBe("host_oss");

    closeNewest(4400);
    await elapse(RECONNECT_BACKOFF_MS[0]);

    expect(terminalSessionMock.instances).toHaveLength(2);
    expect(terminalSessionMock.instances[1].url).toBe(firstUrl);
    expect(isHostKeyless("host_oss")).toBe(false);
  });

  it("re-dials after a code-less close (1005) — the redeploy-behind-ingress case", async () => {
    // A server redeploy behind a fronting proxy tears the attach socket
    // down without a clean app code reaching the browser, which reports
    // 1005 ("no status"). It must recover exactly like 1006, not dead-end
    // on "Bridge closed: code 1005".
    await renderAndAttach();

    closeNewest(1005);

    expect(screen.getByTestId("terminal-reconnecting")).toBeInTheDocument();
    expect(screen.queryByText(/Bridge closed/)).toBeNull();

    await elapse(RECONNECT_BACKOFF_MS[0]);
    expect(terminalSessionMock.instances).toHaveLength(2);
    expect(terminalSessionMock.instances[0].dispose).toHaveBeenCalled();
  });

  it("does not re-dial after a deliberate server close (4405 terminal-detached)", async () => {
    await renderAndAttach();

    closeNewest(4405);

    // Far beyond every backoff step: any scheduled re-dial would have
    // fired by now. A second instance would mean the policy resurrects
    // terminals the server intentionally ended.
    await elapse(60_000);
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(screen.getByText("Bridge closed: code 4405")).toBeInTheDocument();
    expect(screen.queryByTestId("terminal-reconnecting")).toBeNull();
  });

  it("stops re-dialing once the retry budget is exhausted", async () => {
    await renderAndAttach();

    // Each close→backoff cycle burns one budget entry. The re-dialed
    // connections never reach "connected", so the budget never resets.
    // Cycles are inherently serial: each backoff must elapse before the
    // next close can be driven.
    for (const [attempt, delay] of RECONNECT_BACKOFF_MS.entries()) {
      closeNewest(1006);
      // oxlint-disable-next-line no-await-in-loop
      await elapse(delay);
      // One new instance per attempt; a missing one means a backoff
      // step was skipped, an extra one means double-scheduling.
      expect(terminalSessionMock.instances).toHaveLength(attempt + 2);
    }

    closeNewest(1006);
    await elapse(60_000);
    // Budget exhausted: the final close sticks as the dead-end overlay
    // and no further sessions are constructed.
    expect(terminalSessionMock.instances).toHaveLength(RECONNECT_BACKOFF_MS.length + 1);
    expect(screen.getByText("Bridge closed: code 1006")).toBeInTheDocument();
    expect(screen.queryByTestId("terminal-reconnecting")).toBeNull();
  });

  it("restores the retry budget after a connection that stayed up past the stability window", async () => {
    await renderAndAttach();

    // Exhaust the budget with instant drops (serial by nature: each
    // backoff must elapse before the next close can be driven).
    for (const [, delay] of RECONNECT_BACKOFF_MS.entries()) {
      closeNewest(1006);
      // oxlint-disable-next-line no-await-in-loop
      await elapse(delay);
    }
    const exhausted = terminalSessionMock.instances.length;

    // The last re-dial succeeds and stays connected past the stability
    // window — this drop is a fresh outage, not the same flapping one.
    act(() => {
      terminalSessionMock.instances.at(-1)!.onState({ kind: "connected" });
    });
    await elapse(RECONNECT_STABLE_MS);
    closeNewest(1006);
    await elapse(RECONNECT_BACKOFF_MS[0]);

    // One more instance proves the budget reset; staying at `exhausted`
    // would mean a long-lived terminal gets only 5 reconnects per page
    // load instead of 5 per outage.
    expect(terminalSessionMock.instances).toHaveLength(exhausted + 1);
  });

  it("re-dials as soon as the tab becomes visible, without waiting out the backoff", async () => {
    // Simulate the report: the drop is discovered while the tab is
    // hidden, and the user returns before any timer fires.
    const visibility = { value: "hidden" as DocumentVisibilityState };
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => visibility.value,
    });
    try {
      await renderAndAttach();
      closeNewest(1006);

      // Still hidden: a visibilitychange that is not a reveal (e.g.
      // another hide event) must not trigger the re-dial.
      act(() => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await act(async () => {});
      expect(terminalSessionMock.instances).toHaveLength(1);

      visibility.value = "visible";
      act(() => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await act(async () => {});
      // The reveal re-dialed immediately — no timer was advanced, so a
      // missing second instance means the visibility path isn't wired.
      expect(terminalSessionMock.instances).toHaveLength(2);
    } finally {
      // Restore the default prototype getter for later tests.
      delete (document as { visibilityState?: unknown }).visibilityState;
    }
  });

  it.each([1006, 4400])(
    "re-dials a hidden terminal after exhausting retries for close %s",
    async (code) => {
      vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
      setSessionHost("conv_abc", "host_oss");
      // A warm surface parked behind another session's view: the transport
      // flaps with nobody watching and the background reconnect loop burns
      // its whole budget.
      const { rerender } = render(
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />,
      );
      await act(async () => {});
      expect(terminalSessionMock.instances).toHaveLength(1);

      for (const [, delay] of RECONNECT_BACKOFF_MS.entries()) {
        closeNewest(code);
        // oxlint-disable-next-line no-await-in-loop
        await elapse(delay);
      }
      closeNewest(code);
      await elapse(60_000);
      const exhausted = RECONNECT_BACKOFF_MS.length + 1;
      expect(terminalSessionMock.instances).toHaveLength(exhausted);

      // Reveal: a user is now looking at the dead pane — that is the retry
      // signal, same as a tab thaw. One fresh dial, budget restored.
      rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active />);
      await act(async () => {});
      expect(terminalSessionMock.instances).toHaveLength(exhausted + 1);
      expect(terminalSessionMock.instances.at(-1)!.url).toBe(terminalSessionMock.instances[0].url);
      expect(isHostKeyless("host_oss")).toBe(false);
    },
  );

  it("does not resurrect a deliberately closed terminal on reveal", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active={false} />,
    );
    await act(async () => {});
    closeNewest(4405);
    await elapse(60_000);
    expect(terminalSessionMock.instances).toHaveLength(1);

    // The server ended this terminal on purpose; revealing the surface
    // must keep the dead-end overlay, not loop on the same answer.
    rerender(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" active />);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(screen.getByText("Bridge closed: code 4405")).toBeInTheDocument();
  });
});

/** A session snapshot read made by the host resolver, held until the test answers it. */
interface HeldSnapshotLookup {
  /** Answers with the session's host; null is a hostless session. */
  answer: (hostId: string | null) => void;
  /** Answers with a server error, so the lookup rejects. */
  fail: () => void;
}

/**
 * The host resolver learns a session's host from its snapshot GET. Answering that
 * read at `fetch` keeps the real discovery path in the test, so a host reaches the
 * dial only through it.
 */
function holdSessionSnapshotLookups(): HeldSnapshotLookup[] {
  const lookups: HeldSnapshotLookup[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(
      (input: RequestInfo | URL) =>
        new Promise<Response>((resolve) => {
          const sessionId = decodeURIComponent(
            String(input).match(/\/v1\/sessions\/([^/?#]+)/)?.[1] ?? "",
          );
          lookups.push({
            answer: (hostId) =>
              resolve(
                Response.json({
                  id: sessionId,
                  host_id: hostId,
                  labels: {},
                  parent_session_id: null,
                }),
              ),
            fail: () => resolve(Response.json({ error: { code: "internal" } }, { status: 500 })),
          });
        }),
    ),
  );
  return lookups;
}

/** Registers the app's host resolver as main.tsx does, over a test QueryClient. */
function registerProductionHostResolver(): void {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setSessionHostResolver((sessionId, options) =>
    prefetchSessionHostChain(queryClient, sessionId, options),
  );
}

describe("first dial on a host-routed attach", () => {
  afterEach(() => {
    setSessionHostResolver(null);
    vi.unstubAllGlobals();
    for (const sessionId of [
      "conv_host_first_dial",
      "conv_host_off",
      "conv_host_warm",
      "conv_host_superseded",
      "conv_host_hostless",
      "conv_host_lookup_failed",
    ]) {
      setSessionHost(sessionId, null);
    }
  });

  it("waits for the session host before the first dial when host routing is on", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    registerProductionHostResolver();
    const lookups = holdSessionSnapshotLookups();

    // The host is unknown at mount. The first dial must wait for the lookup so
    // it carries the key; an unkeyed dial to the wrong replica costs a handshake.
    render(<TerminalView sessionId="conv_host_first_dial" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(lookups).toHaveLength(1));
    expect(terminalSessionMock.instances).toHaveLength(0);

    await act(async () => lookups[0].answer("host_oss"));
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(
      new URL(terminalSessionMock.instances[0].url).searchParams.get("omnigent_slice_key"),
    ).toBe("host_oss");
  });

  it("does not consult the host resolver when host routing is off", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "false");
    registerProductionHostResolver();
    const lookups = holdSessionSnapshotLookups();

    render(<TerminalView sessionId="conv_host_off" terminalId="terminal_bash_s1" />);
    await act(async () => {});

    expect(lookups).toHaveLength(0);
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(
      new URL(terminalSessionMock.instances[0].url).searchParams.has("omnigent_slice_key"),
    ).toBe(false);
  });

  it("dials keyed at once, without a lookup, when the host is already known", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    setSessionHost("conv_host_warm", "host_warm");
    registerProductionHostResolver();
    // A held lookup never settles on its own, so any lookup would also hold the dial.
    const lookups = holdSessionSnapshotLookups();

    render(<TerminalView sessionId="conv_host_warm" terminalId="terminal_bash_s1" />);
    await act(async () => {});

    expect(lookups).toHaveLength(0);
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(
      new URL(terminalSessionMock.instances[0].url).searchParams.get("omnigent_slice_key"),
    ).toBe("host_warm");
  });

  it("does not dial when the view unmounts while the host lookup is pending", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    registerProductionHostResolver();
    const lookups = holdSessionSnapshotLookups();

    const { unmount } = render(
      <TerminalView sessionId="conv_host_superseded" terminalId="terminal_bash_s1" />,
    );
    await waitFor(() => expect(lookups).toHaveLength(1));

    unmount();
    // The lookup still finds a host; the unmounted view must not dial on it.
    await act(async () => lookups[0].answer("host_superseded"));
    expect(terminalSessionMock.instances).toHaveLength(0);
  });

  it("falls back to the client's own key when the lookup settles without finding a host", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    registerProductionHostResolver();
    const lookups = holdSessionSnapshotLookups();

    render(<TerminalView sessionId="conv_host_hostless" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(lookups).toHaveLength(1));
    await act(async () => lookups[0].answer(null));

    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(
      new URL(terminalSessionMock.instances[0].url).searchParams.get("omnigent_slice_key"),
    ).toBe(clientRoutingKey());
  });

  it("still attaches with the client's own key when the session lookup fails", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    registerProductionHostResolver();
    const lookups = holdSessionSnapshotLookups();

    render(<TerminalView sessionId="conv_host_lookup_failed" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(lookups).toHaveLength(1));
    await act(async () => lookups[0].fail());

    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(
      new URL(terminalSessionMock.instances[0].url).searchParams.get("omnigent_slice_key"),
    ).toBe(clientRoutingKey());
  });
});

describe("files pasted or dropped on a terminal", () => {
  function renderWithFileInput(enabled: boolean) {
    render(
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { terminal_file_upload: enabled } }}
      >
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
      </CapabilitiesProvider>,
    );
  }

  /** The element the engine mounts into; a paste or drop on it bubbles through the pane. */
  function engineMount(): HTMLElement {
    const mount = screen.getByTestId("terminal-view").querySelector(".p-3 > div");
    if (!(mount instanceof HTMLElement)) throw new Error("terminal mount not found");
    return mount;
  }

  const screenshot = () => new File(["png"], "shot.png", { type: "image/png" });

  it("shows a drop cue and says a dropped file wasn't added", async () => {
    sendTerminalFileMock.mockReset();
    renderWithFileInput(true);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    fireEvent.dragEnter(engineMount(), { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toHaveTextContent("Drop to add the file");
    // Not connected yet, so nothing can be typed: the drop is taken and said so.
    const delivered = fireEvent.drop(engineMount(), {
      dataTransfer: { types: ["Files"], files: [screenshot()] },
    });

    expect(delivered).toBe(false);
    expect(screen.queryByTestId("file-drop-overlay")).toBeNull();
    expect(
      await screen.findByText("shot.png wasn't added. Attach it in the chat instead."),
    ).toBeInTheDocument();
    // Not connected, so nothing goes to the terminal's computer either.
    expect(sendTerminalFileMock).not.toHaveBeenCalled();
  });

  it("leaves file pastes and drops alone while the feature is off", async () => {
    renderWithFileInput(false);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));

    fireEvent.dragEnter(engineMount(), { dataTransfer: { types: ["Files"], files: [] } });
    const delivered = fireEvent.drop(engineMount(), {
      dataTransfer: { types: ["Files"], files: [screenshot()] },
    });

    expect(delivered).toBe(true);
    expect(screen.queryByTestId("file-drop-overlay")).toBeNull();
    expect(screen.queryByText(/wasn't added/)).toBeNull();
  });
});

describe("items dropped on a terminal on this machine", () => {
  type Shell = Record<string, unknown>;

  function installShell(shell: Shell | null) {
    if (shell === null) delete (window as { omnigentDesktop?: unknown }).omnigentDesktop;
    else (window as { omnigentDesktop?: unknown }).omnigentDesktop = { kind: "electron", ...shell };
  }

  /** A shell on host_local that answers `answer` (or a promise of one) for every drop. */
  function capableShell(answer: unknown = { ok: true, paths: ["/Users/example/shot one.png"] }) {
    const ask = vi.fn(async () => answer);
    installShell({
      getHostIdentity: async () => ({ cliInstalled: true, hostId: "host_local" }),
      onHostStatusChanged: () => () => {},
      getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }),
      terminalLocalPaths: ask,
      cancelTerminalLocalPaths: vi.fn(),
    });
    return ask;
  }

  beforeEach(() => {
    resetTerminalLocalPathsForTests();
    resetDesktopHostIdForTests();
    setSessionHost("conv_abc", "host_local");
    sendTerminalFileMock.mockReset();
  });

  afterEach(() => installShell(null));

  async function renderConnected() {
    render(
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { terminal_file_upload: true } }}
      >
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />
      </CapabilitiesProvider>,
    );
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    act(() => terminalSessionMock.instances[0].onState({ kind: "connected" }));
    // Let the shell's feature and host answers land.
    await act(async () => {});
  }

  function mount(): HTMLElement {
    const element = screen.getByTestId("terminal-view").querySelector(".p-3 > div");
    if (!(element instanceof HTMLElement)) throw new Error("terminal mount not found");
    return element;
  }

  const shot = () => new File(["png"], "shot one.png", { type: "image/png" });

  it("types a dropped item's own path, escaped, into this terminal", async () => {
    const ask = capableShell();
    await renderConnected();

    fireEvent.dragEnter(mount(), { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toHaveTextContent("Drop to add the path");
    const file = shot();
    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [file] } });

    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledWith(
        "/Users/example/shot\\ one.png ",
        expect.any(Function),
      ),
    );
    expect(ask).toHaveBeenCalledWith(
      expect.objectContaining({ sessionHostId: "host_local", files: [file] }),
    );
    expect(terminalSessionMock.instances[0].focus).toHaveBeenCalled();
    expect(screen.queryByText(/wasn't added/)).toBeNull();
  });

  // Older and partial shells can't answer own paths: the file is sent and its staged path typed.
  it.each([
    ["an older shell", { getDesktopFeatures: async () => ({}) }],
    [
      "a shell with the methods but not the feature",
      {
        getDesktopFeatures: async () => ({}),
        terminalLocalPaths: vi.fn(),
        cancelTerminalLocalPaths: vi.fn(),
      },
    ],
    [
      "a shell with the feature but not the methods",
      { getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }) },
    ],
  ])("sends the file and types its staged path in %s", async (_case, shell) => {
    installShell(shell);
    sendTerminalFileMock.mockResolvedValue({ ok: true, path: "/staged/drop/shot one.png" });
    await renderConnected();

    fireEvent.dragEnter(mount(), { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toHaveTextContent("Drop to add the file");
    const file = shot();
    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [file] } });

    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledWith(
        "/staged/drop/shot\\ one.png ",
        expect.any(Function),
      ),
    );
    expect(sendTerminalFileMock).toHaveBeenCalledWith(
      "conv_abc",
      "terminal_bash_s1",
      file,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  // A capable shell on this computer: a session elsewhere gets the file sent, not its own path.
  it("sends a drop on a terminal of another computer there, without asking the shell", async () => {
    const ask = capableShell();
    sendTerminalFileMock.mockResolvedValue({ ok: true, path: "/staged/drop/shot one.png" });
    setSessionHost("conv_abc", "host_remote");
    await renderConnected();

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });

    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledWith(
        "/staged/drop/shot\\ one.png ",
        expect.any(Function),
      ),
    );
    expect(ask).not.toHaveBeenCalled();
  });

  // The shell hasn't said which host this computer is: the session may be here.
  it("refuses a drop while the shell hasn't said which host this computer is", async () => {
    const ask = vi.fn();
    installShell({
      getHostIdentity: () => new Promise(() => {}),
      onHostStatusChanged: () => () => {},
      getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }),
      terminalLocalPaths: ask,
      cancelTerminalLocalPaths: vi.fn(),
    });
    await renderConnected();

    // The shell types paths, but hasn't said which host is here: the cue doesn't promise a drop.
    fireEvent.dragEnter(mount(), { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toHaveTextContent(
      "Files can't be added to a terminal yet",
    );
    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });

    expect(
      await screen.findByText("shot one.png wasn't added. Drop it again in a moment."),
    ).toBeInTheDocument();
    expect(ask).not.toHaveBeenCalled();
    expect(sendTerminalFileMock).not.toHaveBeenCalled();
  });

  // Until the shell says whether it types paths, a drop here could be a local file or folder.
  it("refuses a drop while the shell hasn't said whether it types paths", async () => {
    let features: (value: unknown) => void = () => {};
    const ask = vi.fn(async () => ({ ok: true, paths: ["/Users/example/folder"] }));
    installShell({
      getHostIdentity: async () => ({ cliInstalled: true, hostId: "host_local" }),
      onHostStatusChanged: () => () => {},
      getDesktopFeatures: () =>
        new Promise((resolve) => {
          features = resolve;
        }),
      terminalLocalPaths: ask,
      cancelTerminalLocalPaths: vi.fn(),
    });
    await renderConnected();
    const folder = new File([""], "folder");
    const items = [{ kind: "file", webkitGetAsEntry: () => ({ isDirectory: true }) }];

    fireEvent.dragEnter(mount(), { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toHaveTextContent(
      "Files can't be added to a terminal yet",
    );
    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [folder], items } });

    expect(
      await screen.findByText("folder wasn't added. Drop it again in a moment."),
    ).toBeInTheDocument();
    expect(sendTerminalFileMock).not.toHaveBeenCalled();
    expect(ask).not.toHaveBeenCalled();

    // Once the shell answers, the same drop types the folder's own path.
    await act(async () => features({ terminalLocalPaths: { version: 1 } }));
    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [folder], items } });
    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledWith(
        "/Users/example/folder ",
        expect.any(Function),
      ),
    );
    expect(sendTerminalFileMock).not.toHaveBeenCalled();
  });

  it("sends a drop when the shell says this computer has no host", async () => {
    installShell({
      getHostIdentity: async () => ({ cliInstalled: false, hostId: null }),
      onHostStatusChanged: () => () => {},
      getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }),
      terminalLocalPaths: vi.fn(),
      cancelTerminalLocalPaths: vi.fn(),
    });
    sendTerminalFileMock.mockResolvedValue({ ok: true, path: "/staged/drop/shot one.png" });
    await renderConnected();

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });

    await waitFor(() => expect(sendTerminalFileMock).toHaveBeenCalledTimes(1));
  });

  function deferredShell() {
    let answer: (value: unknown) => void = () => {};
    capableShell(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    return (value: unknown) => act(async () => answer(value));
  }

  const stoppedMessage =
    "shot one.png wasn't added because the terminal changed while it was being added. Drop it again.";

  // Typing then would put the path in front of whatever the user types next, in a shell.
  it("types nothing when the user moved to another field before the answer", async () => {
    const answer = deferredShell();
    render(<input aria-label="Message" />);
    await renderConnected();

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });
    screen.getByRole("textbox", { name: "Message" }).focus();
    await answer({ ok: true, paths: ["/Users/example/shot one.png"] });

    expect(await screen.findByText(stoppedMessage)).toBeInTheDocument();
    expect(terminalSessionMock.instances[0].pasteCommand).not.toHaveBeenCalled();
    expect(terminalSessionMock.instances[0].focus).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Message" }));
  });

  function fileInputTree(props: { active?: boolean; shown?: boolean; takesDrops?: boolean }) {
    return (
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { terminal_file_upload: true } }}
      >
        <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" {...props} />
      </CapabilitiesProvider>
    );
  }

  async function renderShown(props: { active?: boolean; shown?: boolean; takesDrops?: boolean }) {
    const view = render(fileInputTree(props));
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    act(() => terminalSessionMock.instances[0].onState({ kind: "connected" }));
    await act(async () => {});
    return view;
  }

  it("types nothing when the terminal is hidden before the answer", async () => {
    const answer = deferredShell();
    const view = await renderShown({});

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });
    view.rerender(fileInputTree({ active: false, shown: false }));
    await answer({ ok: true, paths: ["/Users/example/shot one.png"] });

    expect(await screen.findByText(stoppedMessage)).toBeInTheDocument();
    expect(terminalSessionMock.instances[0].pasteCommand).not.toHaveBeenCalled();
  });

  // A split's other pane is on screen without the keyboard; a drop on it is meant for it.
  it("types into a shown split pane that doesn't hold the keyboard", async () => {
    capableShell();
    render(<input aria-label="Other pane" />);
    await renderShown({ active: false, shown: true });
    screen.getByLabelText("Other pane").focus();

    fireEvent.dragEnter(mount(), { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toHaveTextContent("Drop to add the path");
    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });

    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledWith(
        "/Users/example/shot\\ one.png ",
        expect.any(Function),
      ),
    );
    expect(terminalSessionMock.instances[0].focus).toHaveBeenCalled();
    expect(screen.queryByText(stoppedMessage)).toBeNull();
  });

  it("still types when the unfocused pane takes the keyboard before the answer", async () => {
    const answer = deferredShell();
    const view = await renderShown({ active: false, shown: true });

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });
    view.rerender(fileInputTree({ active: true, shown: true }));
    await answer({ ok: true, paths: ["/Users/example/shot one.png"] });

    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledTimes(1),
    );
  });

  it("types nothing when the unfocused pane stops being shown before the answer", async () => {
    const answer = deferredShell();
    const view = await renderShown({ active: false, shown: true });

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });
    view.rerender(fileInputTree({ active: false, shown: false }));
    await answer({ ok: true, paths: ["/Users/example/shot one.png"] });

    expect(await screen.findByText(stoppedMessage)).toBeInTheDocument();
    expect(terminalSessionMock.instances[0].pasteCommand).not.toHaveBeenCalled();
  });

  it("takes no drop on a terminal that isn't shown", async () => {
    const ask = capableShell();
    await renderShown({ active: false, shown: false });

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });

    expect(await screen.findByText(/wasn't added/)).toBeInTheDocument();
    expect(ask).not.toHaveBeenCalled();
    expect(terminalSessionMock.instances[0].pasteCommand).not.toHaveBeenCalled();
  });

  // A grid's unselected cell is on screen but not shown; a drop on it is meant for it.
  it("types into a terminal that takes drops while not shown", async () => {
    capableShell();
    await renderShown({ active: false, shown: false, takesDrops: true });

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });

    await waitFor(() =>
      expect(terminalSessionMock.instances[0].pasteCommand).toHaveBeenCalledWith(
        "/Users/example/shot\\ one.png ",
        expect.any(Function),
      ),
    );
    expect(screen.queryByText(/wasn't added/)).toBeNull();
  });

  // The session moved hosts while the shell looked: the answer was about another machine.
  it("types nothing when the session's host changes before the answer", async () => {
    let answer: (value: unknown) => void = () => {};
    capableShell(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    await renderConnected();

    fireEvent.drop(mount(), { dataTransfer: { types: ["Files"], files: [shot()] } });
    setSessionHost("conv_abc", "host_other");
    await act(async () => answer({ ok: true, paths: ["/Users/example/shot one.png"] }));

    expect(
      await screen.findByText(
        "shot one.png wasn't added because the terminal changed while it was being added. Drop it again.",
      ),
    ).toBeInTheDocument();
    expect(terminalSessionMock.instances[0].pasteCommand).not.toHaveBeenCalled();
  });
});

describe("terminal key bar", () => {
  function withPointer(pointer: "fine" | "coarse") {
    vi.spyOn(window, "matchMedia").mockImplementation(
      (query: string) =>
        ({
          matches: query === `(pointer: ${pointer})`,
          media: query,
          addEventListener: () => {},
          removeEventListener: () => {},
        }) as unknown as MediaQueryList,
    );
  }
  const keyBar = () => screen.getByRole("toolbar", { name: "Terminal keys" });

  it("sends keys and arms Ctrl through the session on a touch client", async () => {
    withPointer("coarse");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    const session = terminalSessionMock.instances[0];
    expect(within(keyBar()).getByRole("button", { name: "Esc" })).toBeDisabled();
    act(() => session.onState({ kind: "connected" }));

    fireEvent.click(within(keyBar()).getByRole("button", { name: "Esc" }));
    fireEvent.click(within(keyBar()).getByRole("button", { name: "Up" }));
    expect(session.sendTouchKey.mock.calls).toEqual([["escape"], ["up"]]);
    // A tap leaves focus, and with it the on-screen keyboard, where it was.
    for (const name of ["Esc", "Tab", "Ctrl", "Left"]) {
      expect(fireEvent.pointerDown(within(keyBar()).getByRole("button", { name }))).toBe(false);
    }

    const ctrl = within(keyBar()).getByRole("button", { name: "Ctrl" });
    const focusCalls = session.focus.mock.calls.length;
    fireEvent.click(ctrl);
    expect(ctrl).toHaveAttribute("aria-pressed", "true");
    // The keyboard comes up for the chord's letter.
    expect(session.focus.mock.calls.length).toBeGreaterThan(focusCalls);
    const onUsed = session.armCtrl.mock.lastCall?.[0] as () => void;
    act(() => onUsed());
    expect(ctrl).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(ctrl);
    fireEvent.click(ctrl);
    expect(ctrl).toHaveAttribute("aria-pressed", "false");
    expect(session.armCtrl).toHaveBeenLastCalledWith(null);
    fireEvent.click(ctrl);
    fireEvent.click(within(keyBar()).getByRole("button", { name: "Tab" }));
    expect(ctrl).toHaveAttribute("aria-pressed", "false");
    expect(session.sendTouchKey).toHaveBeenLastCalledWith("tab");

    // A dropped connection resets the bar, and the session must not keep Ctrl armed.
    fireEvent.click(within(keyBar()).getByRole("button", { name: "Ctrl" }));
    expect(session.armCtrl.mock.lastCall?.[0]).toEqual(expect.any(Function));
    act(() => session.onState({ kind: "connecting" }));
    expect(session.armCtrl).toHaveBeenLastCalledWith(null);
    expect(within(keyBar()).getByRole("button", { name: "Ctrl" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("is not shown with a mouse or on a read-only terminal", async () => {
    withPointer("fine");
    const { unmount } = render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(1));
    expect(screen.queryByRole("toolbar", { name: "Terminal keys" })).toBeNull();
    unmount();
    withPointer("coarse");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" readOnly />);
    await waitFor(() => expect(terminalSessionMock.instances).toHaveLength(2));
    expect(screen.queryByRole("toolbar", { name: "Terminal keys" })).toBeNull();
  });
});

describe("keyless re-dial after a wrong-replica close", () => {
  // Where the slice key itself can misroute, a 4400 close means "dial again
  // without the key". The session's host is known, so the first dial is keyed.
  beforeEach(() => {
    vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "true");
    setSessionHost("conv_abc", "host_b");
  });

  afterEach(() => {
    setSessionHost("conv_abc", null);
    setSessionHost("conv_def", null);
    // The keyless mark is module-scoped; clear it so it cannot leak into later tests.
    clearHostKeyless("host_b");
    clearHostKeyless("host_c");
  });

  /** The slice key an attach URL carries, or null when it dials unkeyed. */
  function sliceKeyOf(url: string): string | null {
    return new URL(url).searchParams.get("omnigent_slice_key");
  }

  function closeNewest(code: number): void {
    act(() => {
      terminalSessionMock.instances.at(-1)!.onState({
        kind: "closed",
        reason: `code ${code}`,
        code,
      });
    });
  }

  it("re-dials once without the slice key after a 4400 close", async () => {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(sliceKeyOf(terminalSessionMock.instances[0].url)).toBe("host_b");

    closeNewest(4400);
    await act(async () => {});

    // An immediate re-dial, with no backoff, that drops the key.
    expect(terminalSessionMock.instances).toHaveLength(2);
    expect(sliceKeyOf(terminalSessionMock.instances[1].url)).toBeNull();
    expect(terminalSessionMock.instances[0].dispose).toHaveBeenCalled();
    expect(isHostKeyless("host_b")).toBe(true);
    expect(screen.queryByText(/Bridge closed/)).toBeNull();
  });

  it("stops when the keyless re-dial gets a 4400 too", async () => {
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await act(async () => {});
    closeNewest(4400);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(2);

    // The host is unreachable from here either way: a dead end, not a loop.
    closeNewest(4400);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(2);
    expect(screen.getByText(/Bridge closed/)).toBeInTheDocument();
    expect(screen.queryByTestId("terminal-reconnecting")).toBeNull();
  });

  it("dials unkeyed from the start when the host is already marked keyless", async () => {
    markHostKeyless("host_b");
    render(<TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(1);
    expect(sliceKeyOf(terminalSessionMock.instances[0].url)).toBeNull();
  });

  it("dials the next session keyed after a retarget, not keyless", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />,
    );
    await act(async () => {});
    closeNewest(4400);
    await act(async () => {});
    expect(sliceKeyOf(terminalSessionMock.instances[1].url)).toBeNull();

    // The same mount now shows another session, whose host is on the keyed
    // replica. conv_abc's keyless re-dial must not carry over to it.
    setSessionHost("conv_def", "host_c");
    rerender(<TerminalView sessionId="conv_def" terminalId="terminal_bash_s1" />);
    await act(async () => {});
    expect(sliceKeyOf(terminalSessionMock.instances.at(-1)!.url)).toBe("host_c");
  });

  it("dials the next session keyed after a retarget from the keyless dead end", async () => {
    const { rerender } = render(
      <TerminalView sessionId="conv_abc" terminalId="terminal_bash_s1" />,
    );
    await act(async () => {});
    closeNewest(4400);
    await act(async () => {});
    closeNewest(4400);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(2);
    expect(screen.getByText(/Bridge closed/)).toBeInTheDocument();

    // The old session's closing 4400 belongs to it alone: the new session
    // dials once, keyed by its own host, and that host is not marked keyless.
    setSessionHost("conv_def", "host_c");
    rerender(<TerminalView sessionId="conv_def" terminalId="terminal_bash_s1" />);
    await act(async () => {});
    expect(terminalSessionMock.instances).toHaveLength(3);
    expect(sliceKeyOf(terminalSessionMock.instances[2].url)).toBe("host_c");
    expect(isHostKeyless("host_c")).toBe(false);
  });
});
