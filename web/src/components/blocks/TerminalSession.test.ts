// Unit tests for the terminal session's pure helpers.
//
// The full TerminalSession constructor needs a real xterm + WebSocket
// + DOM container, so it's exercised via manual REPL verification (see
// TerminalView.test.ts). `openTerminalLink` is the click handler the
// terminal link provider delegates to — the piece that makes terminal URLs
// open the right way — so we pin it here.

import { toast } from "sonner";
import { Terminal } from "@xterm/xterm";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  SHIFT_ENTER_CSI_U,
  TerminalSession,
  WHEEL_REPORTS_MAX_PER_EVENT,
  applyTerminalCopy,
  ctrlChord,
  decodeTerminalClipboardBase64,
  hadRecentTerminalInput,
  isUnexpectedTerminalClose,
  loadWebglRenderer,
  openTerminalLink,
  parseTerminalClipboardMessage,
  resolveTerminalWorkspaceFileLink,
  sgrWheelReports,
  terminalFitReserveWidth,
  terminalTheme,
  terminalKeyEventPayload,
  terminalTouchKeyBytes,
  touchScrollPayload,
  type ConnectionState,
  wheelReportPayload,
  type WheelMouseState,
  type WheelScreenMetrics,
} from "./TerminalSession";
import { terminalSurfaceColors } from "@/lib/terminalPalette";
import { PALETTES } from "@/lib/themePalette";
import { DEFAULT_FIND_OPTIONS } from "@/components/FindBar";
import { terminalFindColors, terminalSearchOptions } from "./terminalFind";

describe("openTerminalLink", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("opens the uri in a new tab with noopener,noreferrer", () => {
    // Stub window.open so we observe the call without spawning a tab.
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const event = new MouseEvent("click");

    openTerminalLink(event, "https://example.com/foo");

    // Proves the handler routes the detected URL to a new tab with the
    // hardening flags. If it regressed to navigating in-place, _blank
    // would be missing and the live terminal session would be torn down.
    expect(openSpy).toHaveBeenCalledWith(
      "https://example.com/foo",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("routes same-origin session links in-place without opening a new tab", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const pushSpy = vi.spyOn(window.history, "pushState");
    const event = new MouseEvent("click");
    const preventSpy = vi.spyOn(event, "preventDefault");

    openTerminalLink(event, `${window.location.origin}/c/conv_next`);

    expect(preventSpy).toHaveBeenCalledOnce();
    expect(openSpy).not.toHaveBeenCalled();
    expect(pushSpy).toHaveBeenCalledWith(null, "", "/c/conv_next");
  });

  it("keeps the router's history index on the entry it pushes", () => {
    window.history.replaceState({ usr: null, key: "start", idx: 3 }, "", "/c/conv_a");
    openTerminalLink(new MouseEvent("click"), `${window.location.origin}/c/conv_b`);
    expect(window.history.state).toEqual({ usr: null, key: expect.any(String), idx: 4 });
    expect(window.location.pathname).toBe("/c/conv_b");
  });

  it("does not reopen the current same-origin session link", () => {
    window.history.replaceState(null, "", "/c/conv_current");
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const pushSpy = vi.spyOn(window.history, "pushState");
    const event = new MouseEvent("click");

    openTerminalLink(event, `${window.location.origin}/c/conv_current`);

    expect(openSpy).not.toHaveBeenCalled();
    expect(pushSpy).not.toHaveBeenCalled();
  });

  it("rebases session links under the configured base path", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    window.history.replaceState(null, "", "/proxy/6767/");
    try {
      const pushSpy = vi.spyOn(window.history, "pushState");
      const event = new MouseEvent("click");
      // Unprefixed terminal link is rebased under the basename.
      openTerminalLink(event, `${window.location.origin}/c/conv_x`);
      expect(pushSpy).toHaveBeenCalledWith(null, "", "/proxy/6767/c/conv_x");
      // Already-prefixed link is pushed unchanged (idempotent, no doubling).
      openTerminalLink(event, `${window.location.origin}/proxy/6767/c/conv_y`);
      expect(pushSpy).toHaveBeenCalledWith(null, "", "/proxy/6767/c/conv_y");
    } finally {
      delete window.__OMNIGENT_BASE_PATH__;
    }
  });

  it("prevents the click's default in-place navigation", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    const event = new MouseEvent("click");
    const preventSpy = vi.spyOn(event, "preventDefault");

    openTerminalLink(event, "https://example.com/foo");

    // Without preventDefault the click's default navigation would unload the
    // SPA (and kill the WebSocket-attached terminal) before window.open's
    // tab is usable.
    expect(preventSpy).toHaveBeenCalledOnce();
  });

  it("lets the app consume an OSC 8 file link instead of opening the browser", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const onFileLink = vi.fn(() => true);
    const event = new MouseEvent("click");

    openTerminalLink(event, "file:///home/u/ws/src/app.ts#L42", onFileLink);

    expect(onFileLink).toHaveBeenCalledWith("file:///home/u/ws/src/app.ts#L42");
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("keeps the normal external-link path when the app declines a link", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    openTerminalLink(new MouseEvent("click"), "https://example.com/foo", () => false);

    expect(openSpy).toHaveBeenCalledWith(
      "https://example.com/foo",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it.each([
    "file:///etc/hosts#L1",
    "javascript:alert(document.domain)",
    "data:text/html,<script>alert(1)</script>",
    "mailto:user@example.com",
  ])("does not browser-open a declined non-HTTP OSC 8 link: %s", (uri) => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    openTerminalLink(new MouseEvent("click"), uri, () => false);

    expect(openSpy).not.toHaveBeenCalled();
  });
});

describe("resolveTerminalWorkspaceFileLink", () => {
  const ROOT = "/home/u/ws";
  const HOME = "/home/u";

  it.each([
    ["file:///home/u/ws/src/app.ts", "src/app.ts", null],
    ["file:///home/u/ws/src/app.ts:42", "src/app.ts", 42],
    ["file:///home/u/ws/src/app.ts:42:7", "src/app.ts", 42],
    ["file:///home/u/ws/src/app.ts#L43", "src/app.ts", 43],
    ["file:///home/u/ws/src/app.ts#L44C3", "src/app.ts", 44],
    ["file:///home/u/ws/Design%20Notes.md#L46", "Design Notes.md", 46],
  ])("resolves %s", (uri, path, line) => {
    expect(resolveTerminalWorkspaceFileLink(uri, ROOT, HOME)).toEqual({ path, line });
  });

  it.each([
    ["file:///home/u/ws/src/app.ts#L45-L50", 45, 50],
    ["file:///home/u/ws/src/app.ts:45-50", 45, 50],
    ["file:///home/u/ws/src/app.ts:50-45", 50, undefined],
  ])("carries the cited range of %s", (uri, line, endLine) => {
    expect(resolveTerminalWorkspaceFileLink(uri, ROOT, HOME)).toStrictEqual({
      path: "src/app.ts",
      line,
      ...(endLine ? { endLine } : {}),
    });
  });

  it.each([
    "https://example.com/src/app.ts#L42",
    "file:///etc/hosts#L1",
    "file:///home/u/ws/src/app.ts#heading",
    "file:///home/u/ws/src/app.ts?line=42",
    "file://fileserver/home/u/ws/src/app.ts#L42",
    "file:///home/u/ws/%E0%A4%A.md#L42",
  ])("rejects a non-workspace or unsafe target: %s", (uri) => {
    expect(resolveTerminalWorkspaceFileLink(uri, ROOT, HOME)).toBeNull();
  });
});

describe("applyTerminalCopy", () => {
  function copyEvent() {
    const setData = vi.fn();
    const preventDefault = vi.fn();
    const event: Pick<ClipboardEvent, "clipboardData" | "preventDefault"> = {
      clipboardData: { setData } as unknown as DataTransfer,
      preventDefault,
    };
    return { event, setData, preventDefault };
  }

  it("writes the selection to the clipboard and prevents default", () => {
    const { event, setData, preventDefault } = copyEvent();

    // A real selection must be placed on the clipboard as text/plain and
    // the browser's default (per-visual-row) copy suppressed, so a
    // soft-wrapped paragraph pastes as the single logical line that
    // getSelection() already reflowed.
    expect(applyTerminalCopy(event, "selected text")).toBe(true);
    expect(setData).toHaveBeenCalledWith("text/plain", "selected text");
    expect(preventDefault).toHaveBeenCalledOnce();
  });

  it("does nothing when there is no selection", () => {
    const { event, setData, preventDefault } = copyEvent();

    // With no selection the event must be left untouched so the browser's
    // default copy behavior still applies (and we never clobber the
    // clipboard with an empty string).
    expect(applyTerminalCopy(event, "")).toBe(false);
    expect(setData).not.toHaveBeenCalled();
    expect(preventDefault).not.toHaveBeenCalled();
  });
});

describe("tmux clipboard parsing", () => {
  function utf8Base64(text: string): string {
    const bytes = new TextEncoder().encode(text);
    return btoa(String.fromCharCode(...bytes));
  }

  it("decodes bounded UTF-8 base64", () => {
    expect(decodeTerminalClipboardBase64(utf8Base64("hello λ\nworld"))).toBe("hello λ\nworld");
    expect(decodeTerminalClipboardBase64("not base64")).toBeNull();
    expect(decodeTerminalClipboardBase64("")).toBeNull();
  });

  it("accepts only the clipboard-write websocket schema", () => {
    const encoded = utf8Base64("from control mode");
    expect(
      parseTerminalClipboardMessage(
        JSON.stringify({ type: "clipboard-write", encoding: "base64", data: encoded }),
      ),
    ).toBe("from control mode");
    expect(
      parseTerminalClipboardMessage(JSON.stringify({ type: "resize", data: encoded })),
    ).toBeNull();
    expect(parseTerminalClipboardMessage("not json")).toBeNull();
  });

  it("requires positive, recent input timing", () => {
    expect(hadRecentTerminalInput(9000, 10_000)).toBe(true);
    expect(hadRecentTerminalInput(0, 100)).toBe(false);
    expect(hadRecentTerminalInput(1000, 10_000)).toBe(false);
    expect(hadRecentTerminalInput(2000, 1000)).toBe(false);
  });
});

describe("loadWebglRenderer", () => {
  it("returns null without throwing when WebGL is unavailable", () => {
    // jsdom has no WebGL context (getContext() is unimplemented), so this
    // exercises the exact degraded environment the fallback exists for:
    // headless CI, a blocklisted GPU, or a browser with WebGL disabled.
    // The function must swallow the failure and return null so the caller
    // keeps the working DOM renderer — a throw here would crash terminal
    // construction and leave the user with no terminal at all.
    const term = new Terminal();
    const container = document.createElement("div");
    term.open(container);

    expect(loadWebglRenderer(term)).toBeNull();

    term.dispose();
  });
});

describe("terminalTheme", () => {
  it("uses a light ANSI bright-black in light mode", () => {
    const theme = terminalTheme(false);

    // Codex paints its prompt/input band with ANSI gray. In the web light
    // theme that gray must be a pale surface so dark prompt text remains
    // readable.
    expect(theme.background).toBe("#ffffff");
    expect(theme.foreground).toBe("#18181b");
    expect(theme.brightBlack).toBe("#e4e4e7");

    // CLIs that assume a dark terminal paint primary text with ANSI
    // white / bright-white. On the white card background those slots must
    // be dark, or the text renders white-on-white and disappears.
    expect(theme.white).toBe("#3f3f46");
    expect(theme.brightWhite).toBe("#18181b");
  });

  it("keeps dark mode terminal surfaces dark", () => {
    const theme = terminalTheme(true);

    // Dark mode should retain the terminal-like contrast the rest of the
    // app expects rather than inheriting the light prompt-band treatment.
    expect(theme.background).toBe("#0a0a0a");
    expect(theme.foreground).toBe("#e4e4e7");
    expect(theme.brightBlack).toBe("#71717a");
  });

  it("keeps the fixed colors whatever theme is on screen, and each selected cell's own color", () => {
    document.documentElement.setAttribute("data-theme", "nord");
    try {
      expect(terminalTheme(false)).toMatchObject({
        background: "#ffffff",
        foreground: "#18181b",
        cursor: "#0891b2",
        cursorAccent: "#ffffff",
        selectionBackground: "#0891b233",
      });
      expect(terminalTheme(true)).toMatchObject({
        background: "#0a0a0a",
        foreground: "#e4e4e7",
        cursor: "#22d3ee",
        cursorAccent: "#0a0a0a",
        selectionBackground: "#22d3ee33",
      });
      for (const isDark of [false, true]) {
        expect(terminalTheme(isDark)).not.toHaveProperty("selectionForeground");
      }
    } finally {
      document.documentElement.removeAttribute("data-theme");
    }
  });

  it("draws selected text as the app's own selection does, given the theme's colors", () => {
    document.documentElement.setAttribute("data-theme", "solarized");
    try {
      const solarized = PALETTES.find((palette) => palette.id === "solarized")!;
      for (const isDark of [false, true]) {
        const tokens = solarized.tokens[isDark ? "dark" : "light"];
        expect(terminalTheme(isDark, terminalSurfaceColors(isDark))).toMatchObject({
          selectionBackground: tokens.selectionBackground,
          selectionForeground: tokens.selectionForeground,
        });
      }
    } finally {
      document.documentElement.removeAttribute("data-theme");
    }
  });

  it("takes its background and text from the theme's colors it's given", () => {
    document.documentElement.setAttribute("data-theme", "nord");
    try {
      const nord = PALETTES.find((palette) => palette.id === "nord")!;
      expect(terminalTheme(false, terminalSurfaceColors(false))).toMatchObject({
        background: nord.tokens.light.background,
        foreground: nord.tokens.light.foreground,
        cursorAccent: nord.tokens.light.background,
        selectionBackground: nord.tokens.light.selectionBackground,
      });
      expect(terminalTheme(true, terminalSurfaceColors(true)).background).toBe(
        nord.tokens.dark.background,
      );
    } finally {
      document.documentElement.removeAttribute("data-theme");
    }
  });
});

describe("terminalKeyEventPayload", () => {
  function keyEvent(init: KeyboardEventInit): KeyboardEvent {
    return new KeyboardEvent("keydown", init);
  }

  it("encodes Shift+Enter as Kitty CSI-u", () => {
    const payload = terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true }));

    // This is the byte sequence prompt-toolkit maps to F20, which the
    // REPL binds to "insert newline". Returning "\x1b\r" here would be
    // the old Alt+Enter fallback, not Kitty/CSI-u support.
    expect(payload).toBe(SHIFT_ENTER_CSI_U);
    expect(payload).toBe("\x1b[13;2u");
  });

  it("maps macOS Cmd line shortcuts to their readline control bytes", () => {
    // WHY: Cmd (metaKey) combos reach neither xterm nor the PTY — native-terminal
    // line editing (delete to start / home / end) silently did nothing.
    expect(terminalKeyEventPayload(keyEvent({ key: "Backspace", metaKey: true }))).toBe("\x15");
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowLeft", metaKey: true }))).toBe("\x01");
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowRight", metaKey: true }))).toBe("\x05");
  });

  it("moves a word on macOS Option+Left/Right, as Ghostty and iTerm send ESC b and ESC f", () => {
    // xterm.js encodes Option+Left as ESC [1;3D, which a default zsh or bash prompt doesn't bind.
    const mac = true;
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowLeft", altKey: true }), mac)).toBe(
      "\x1bb",
    );
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowRight", altKey: true }), mac)).toBe(
      "\x1bf",
    );
  });

  it("leaves Option+arrows with another modifier, and Alt+arrows off macOS, to xterm", () => {
    const mac = true;
    // Option+Shift+Left/Right move a workspace tab; Option+Up/Down have no word meaning.
    for (const init of [
      { key: "ArrowLeft", altKey: true, shiftKey: true },
      { key: "ArrowRight", altKey: true, ctrlKey: true },
      { key: "ArrowUp", altKey: true },
      { key: "ArrowDown", altKey: true },
    ]) {
      expect(terminalKeyEventPayload(keyEvent(init), mac)).toBeNull();
    }
    // Linux and Windows terminals send the modified cursor key, as xterm.js does.
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowLeft", altKey: true }), false)).toBeNull();
    expect(
      terminalKeyEventPayload(keyEvent({ key: "ArrowRight", altKey: true }), false),
    ).toBeNull();
  });

  it("keeps browser-owned Cmd combos off the mapping", () => {
    // Cmd+C/V/K/R (copy/paste/clear/reload) and every Cmd combo with another
    // modifier must keep their browser meaning — only the bare three
    // line-editing combos are synthesized.
    expect(terminalKeyEventPayload(keyEvent({ key: "c", metaKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "v", metaKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "k", metaKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "r", metaKey: true }))).toBeNull();
    // Meta combined with another modifier (e.g. Cmd+Shift+Backspace, or a
    // Windows-flag AltGr-adjacent event) stays on the default path.
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Backspace", metaKey: true, shiftKey: true })),
    ).toBeNull();
    expect(
      terminalKeyEventPayload(keyEvent({ key: "ArrowLeft", metaKey: true, altKey: true })),
    ).toBeNull();
    // Plain, unmodified keys never hit the mapping either.
    expect(terminalKeyEventPayload(keyEvent({ key: "Backspace" }))).toBeNull();
  });

  it("leaves plain Enter on xterm's default path", () => {
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter" }))).toBeNull();
  });

  it("releases Shift+Enter to xterm during an IME composition", () => {
    // xterm consults the custom handler BEFORE its CompositionHelper; claiming
    // the key mid-conversion skips the helper's finalize path and the composed
    // text is dropped. The payload must be null so xterm runs composition
    // handling instead of us sending CSI-u bytes to the PTY.
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true, isComposing: true })),
    ).toBeNull();
    // The 229 keyCode path (Safari/legacy) cannot be set through the
    // constructor init dict, so exercise it with a stub.
    expect(
      terminalKeyEventPayload({
        key: "Enter",
        shiftKey: true,
        keyCode: 229,
      } as unknown as KeyboardEvent),
    ).toBeNull();
    // Without either composition signal the CSI-u payload still applies.
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true }))).toBe(
      SHIFT_ENTER_CSI_U,
    );
  });

  it("does not override other modified Enter combinations", () => {
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", altKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", ctrlKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", metaKey: true }))).toBeNull();
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true, altKey: true })),
    ).toBeNull();
  });
});

describe("touch key bytes", () => {
  it("sends what a keyboard sends for each key bar key", () => {
    expect(terminalTouchKeyBytes("escape", false)).toBe("\x1b");
    expect(terminalTouchKeyBytes("tab", false)).toBe("\t");
    expect(
      (["up", "down", "right", "left"] as const).map((key) => terminalTouchKeyBytes(key, false)),
    ).toEqual(["\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D"]);
    expect(terminalTouchKeyBytes("up", true)).toBe("\x1bOA");
  });

  it("turns a character into its Ctrl chord, or null when it has none", () => {
    expect(ctrlChord("b")).toBe("\x02");
    expect(ctrlChord("B")).toBe("\x02");
    expect(ctrlChord("c")).toBe("\x03");
    expect(ctrlChord("[")).toBe("\x1b");
    expect(ctrlChord(" ")).toBe("\x00");
    expect(ctrlChord("?")).toBe("\x7f");
    expect(ctrlChord("1")).toBeNull();
    expect(ctrlChord("é")).toBeNull();
  });
});

describe("isUnexpectedTerminalClose", () => {
  it("treats transport-shaped close codes as reconnectable", () => {
    // WHY: 1001/1006/1012/1013 happen TO the connection (proxy restart, dead
    // TCP on tab thaw, service restart) rather than being a deliberate end, so
    // a reconnect is appropriate.
    expect(isUnexpectedTerminalClose(1001)).toBe(true);
    expect(isUnexpectedTerminalClose(1006)).toBe(true);
    expect(isUnexpectedTerminalClose(1012)).toBe(true);
    expect(isUnexpectedTerminalClose(1013)).toBe(true);
    // 1005 "no status" is the browser's other no-clean-close sentinel
    // (mirror of 1006); a server redeploy behind an ingress surfaces as
    // 1005. 1011/1014 are the proxy's server-error / bad-gateway codes
    // while the backend restarts.
    expect(isUnexpectedTerminalClose(1005)).toBe(true);
    expect(isUnexpectedTerminalClose(1011)).toBe(true);
    expect(isUnexpectedTerminalClose(1014)).toBe(true);
  });

  it("treats deliberate closes (normal, policy, app 4xxx) as terminal", () => {
    // WHY: 1000 normal, 1008 policy, and the app's 4xxx codes mean the server
    // decided the attach should end — reconnecting would loop or resurrect a
    // terminal the user intentionally left.
    expect(isUnexpectedTerminalClose(1000)).toBe(false);
    expect(isUnexpectedTerminalClose(1008)).toBe(false);
    expect(isUnexpectedTerminalClose(4404)).toBe(false);
    expect(isUnexpectedTerminalClose(4405)).toBe(false);
    expect(isUnexpectedTerminalClose(4500)).toBe(false);
  });
});

describe("sgrWheelReports", () => {
  it("encodes wheel-up as button 64 and wheel-down as 65, one report per line", () => {
    expect(sgrWheelReports(-2, 5, 7)).toBe("\x1b[<64;5;7M\x1b[<64;5;7M");
    expect(sgrWheelReports(1, 1, 1)).toBe("\x1b[<65;1;1M");
  });

  it("emits nothing for zero lines", () => {
    expect(sgrWheelReports(0, 5, 7)).toBe("");
  });
});

describe("wheelReportPayload", () => {
  const sgrModes: WheelMouseState = { mouseTrackingMode: "vt200", sgrEncoding: true };
  const screen: WheelScreenMetrics = {
    left: 0,
    top: 0,
    cellWidth: 8,
    cellHeight: 16,
    cols: 80,
    rows: 24,
  };

  /** Count occurrences of an SGR report prefix without a control-char regex. */
  function countReports(data: string, prefix: string): number {
    return data.split(prefix).length - 1;
  }

  function wheelEvent(
    deltaY: number,
    over: Partial<Pick<WheelEvent, "deltaMode" | "shiftKey" | "clientX" | "clientY">> = {},
  ) {
    return {
      deltaY,
      deltaMode: WheelEvent.DOM_DELTA_PIXEL,
      shiftKey: false,
      clientX: 100,
      clientY: 100,
      ...over,
    };
  }

  it("defers to xterm and resets the carry when mouse tracking is off", () => {
    // WHY: with no app tracking (a plain shell on the control transport) the
    // wheel must scroll xterm's native scrollback, and a stale fraction from a
    // previous tracking-on scroll must not leak into the next one.
    const result = wheelReportPayload(
      wheelEvent(-40),
      { mouseTrackingMode: "none", sgrEncoding: true },
      screen,
      0.9,
    );
    expect(result).toEqual({ consume: false, data: "", partial: 0 });
  });

  it("defers to xterm when the program did not request SGR encoding", () => {
    // WHY: synthesized reports are SGR-formatted; a program tracking the
    // mouse with the legacy default encoding could not parse them.
    const result = wheelReportPayload(
      wheelEvent(-40),
      { mouseTrackingMode: "vt200", sgrEncoding: false },
      screen,
      0,
    );
    expect(result.consume).toBe(false);
  });

  it("defers on shift-wheel, zero delta, and unmeasurable layout, keeping the carry", () => {
    // WHY: shift-wheel mirrors xterm's built-in escape hatch; deltaY 0 is a
    // horizontal-only tick; null screen means layout isn't measurable yet. None
    // of these should destroy accumulated fractional scroll.
    for (const [ev, scr] of [
      [wheelEvent(-40, { shiftKey: true }), screen],
      [wheelEvent(0), screen],
      [wheelEvent(-40), null],
    ] as const) {
      expect(wheelReportPayload(ev, sgrModes, scr, 0.4)).toEqual({
        consume: false,
        data: "",
        partial: 0.4,
      });
    }
  });

  it("accumulates small trackpad deltas across events into whole-line reports", () => {
    // WHY: this is the macOS-trackpad regression this helper exists for —
    // xterm's own conversion damps sub-50px deltas to nearly nothing. Ten 4px
    // ticks over a 16px cell are 2.5 lines and must yield exactly 2 reports,
    // with the remaining half line carried, and every event consumed so
    // xterm's damped path never double-fires.
    let partial = 0;
    let reports = "";
    for (let i = 0; i < 10; i++) {
      const result = wheelReportPayload(wheelEvent(4), sgrModes, screen, partial);
      expect(result.consume).toBe(true);
      partial = result.partial;
      reports += result.data;
    }
    expect(countReports(reports, "\x1b[<65")).toBe(2);
    expect(partial).toBeCloseTo(0.5);
  });

  it("converts a discrete wheel notch to one report per whole line, carrying the rest", () => {
    const result = wheelReportPayload(wheelEvent(-120), sgrModes, screen, 0);
    expect(countReports(result.data, "\x1b[<64")).toBe(7); // 120/16 = 7.5
    expect(result.partial).toBeCloseTo(-0.5);
  });

  it("honors line and page delta modes", () => {
    const line = wheelReportPayload(
      wheelEvent(3, { deltaMode: WheelEvent.DOM_DELTA_LINE }),
      sgrModes,
      screen,
      0,
    );
    expect(countReports(line.data, "\x1b[<65")).toBe(3);

    const page = wheelReportPayload(
      wheelEvent(1, { deltaMode: WheelEvent.DOM_DELTA_PAGE }),
      sgrModes,
      screen,
      0,
    );
    expect(countReports(page.data, "\x1b[<65")).toBe(screen.rows);
  });

  it("caps the reports for one event and discards the excess", () => {
    // WHY: the cap bounds the input burst; discarding (not banking) the excess
    // keeps a pathological delta from continuing to scroll long after the
    // gesture ended.
    const result = wheelReportPayload(wheelEvent(16 * 1000), sgrModes, screen, 0);
    expect(countReports(result.data, "\x1b[<65")).toBe(WHEEL_REPORTS_MAX_PER_EVENT);
    expect(result.partial).toBe(0);
  });

  it("places the report at the pointer's cell, clamped to the grid", () => {
    // clientX 100 / 8px = col 13 (1-based); clientY 100 / 16px = row 7.
    const at = wheelReportPayload(wheelEvent(16), sgrModes, screen, 0);
    expect(at.data).toBe("\x1b[<65;13;7M");

    // Pointer outside the grid clamps to the edges instead of emitting
    // coordinates tmux/the app would reject.
    const clamped = wheelReportPayload(
      wheelEvent(16, { clientX: -50, clientY: 99999 }),
      sgrModes,
      screen,
      0,
    );
    expect(clamped.data).toBe("\x1b[<65;1;24M");
  });
});

describe("touchScrollPayload", () => {
  const noTracking: WheelMouseState = { mouseTrackingMode: "none", sgrEncoding: false };
  const sgrModes: WheelMouseState = { mouseTrackingMode: "vt200", sgrEncoding: true };
  const screen: WheelScreenMetrics = {
    left: 0,
    top: 0,
    cellWidth: 8,
    cellHeight: 16,
    cols: 80,
    rows: 24,
  };

  function drag(previousY: number, currentY: number, clientX = 100) {
    return { previousY, currentY, clientX };
  }

  it("leaves the gesture to the browser when layout is unmeasurable, keeping the carry", () => {
    // WHY: pre-mount (or jsdom) there is no grid to convert pixels to lines;
    // consuming the event would swallow the gesture with no effect at all.
    expect(touchScrollPayload(drag(100, 50), noTracking, null, 0.4)).toEqual({
      consume: false,
      lines: 0,
      data: "",
      partial: 0.4,
    });
  });

  it("scrolls xterm's scrollback when no app is tracking the mouse", () => {
    // WHY: this is the reported bug's exact shape — a plain shell on a phone.
    // Dragging the finger DOWN 64px over 16px cells reveals 4 older lines:
    // negative lines (scrollLines scrolls up for negative amounts), no reports.
    const result = touchScrollPayload(drag(100, 164), noTracking, screen, 0);
    expect(result).toEqual({ consume: true, lines: -4, data: "", partial: 0 });
  });

  it("accumulates small drag steps across moves into whole lines", () => {
    // WHY: touchmove fires with tiny deltas; without a carry a slow drag
    // would floor every step to zero lines and never move at all.
    let partial = 0;
    let lines = 0;
    for (let i = 0; i < 10; i++) {
      const result = touchScrollPayload(
        drag(100 + i * 4, 100 + (i + 1) * 4),
        noTracking,
        screen,
        partial,
      );
      expect(result.consume).toBe(true);
      partial = result.partial;
      lines += result.lines;
    }
    // 40px total / 16px cells = 2.5 lines: 2 whole lines back, 0.5 carried.
    expect(lines).toBe(-2);
    expect(partial).toBeCloseTo(-0.5);
  });

  it("synthesizes SGR wheel reports at the touched cell when the app tracks the mouse", () => {
    // WHY: a mouse-tracking TUI (e.g. Claude Code) owns scrolling; the drag
    // must reach it as wheel reports, exactly like the wheel path. A downward
    // 32px drag is 2 lines of "older" — wheel-up, button 64 — placed at the
    // finger's cell (x 100/8 = col 13, y 164/16 = row 11, 1-based).
    const result = touchScrollPayload(drag(132, 164), sgrModes, screen, 0);
    expect(result.lines).toBe(0);
    expect(result.data).toBe("\x1b[<64;13;11M".repeat(2));
    expect(result.partial).toBe(0);
  });

  it("caps per-step reports and discards the excess on the tracking path", () => {
    // WHY: same flood guard as the wheel path — a giant drag step must not
    // bank hundreds of lines that keep scrolling after the finger stops.
    const result = touchScrollPayload(drag(16 * 1000, 0), sgrModes, screen, 0);
    expect(result.data.split("\x1b[<65").length - 1).toBe(WHEEL_REPORTS_MAX_PER_EVENT);
    expect(result.partial).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// TerminalSession class — wired up against a fake WebSocket + ResizeObserver.
// The real xterm Terminal runs (it already does in jsdom for loadWebglRenderer
// above), but the WebSocket and ResizeObserver globals are stubbed so the
// constructor can complete and we can drive its event handlers directly.
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  binaryType = "blob";
  sent: (string | Uint8Array)[] = [];
  closed = false;
  private listeners: Record<string, ((ev: unknown) => void)[]> = {};
  url: string;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  addEventListener(type: string, fn: (ev: unknown) => void, options?: { signal?: AbortSignal }) {
    const listeners = (this.listeners[type] ??= []);
    listeners.push(fn);
    options?.signal?.addEventListener("abort", () => listeners.splice(listeners.indexOf(fn), 1));
  }

  send(data: string | Uint8Array) {
    this.sent.push(data);
  }

  close() {
    this.closed = true;
    this.readyState = FakeWebSocket.CLOSED;
  }

  // Test helpers to drive the handlers the session registers.
  emit(type: string, ev: unknown) {
    for (const fn of this.listeners[type] ?? []) fn(ev);
  }
  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.emit("open", {});
  }
}

class FakeResizeObserver {
  static instances: FakeResizeObserver[] = [];
  disconnected = false;
  observed: Element[] = [];
  cb: () => void;
  constructor(cb: () => void) {
    this.cb = cb;
    FakeResizeObserver.instances.push(this);
  }
  observe(el: Element) {
    this.observed.push(el);
  }
  disconnect() {
    this.disconnected = true;
  }
}

describe("terminalFitReserveWidth", () => {
  it("holds back the scrollbar's width as the fit does, or nothing without scrollback", () => {
    expect(terminalFitReserveWidth({ options: { scrollback: 1000 } })).toBe(14);
    expect(
      terminalFitReserveWidth({ options: { scrollback: 1000, overviewRuler: { width: 20 } } }),
    ).toBe(20);
    expect(
      terminalFitReserveWidth({ options: { scrollback: 0, overviewRuler: { width: 20 } } }),
    ).toBe(0);
  });
});

describe("TerminalSession", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    FakeResizeObserver.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket);
    vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function makeSession(
    onActivity?: () => void,
    onInput?: () => void,
    clipboardEnabled = true,
    onClipboardRequest?: (text: string) => void,
    focusOnConnect = true,
    adaptCodexPalette = false,
  ) {
    const states: ConnectionState[] = [];
    const container = document.createElement("div");
    document.body.appendChild(container);
    const session = new TerminalSession(
      container,
      "ws://localhost/attach",
      (s) => states.push(s),
      false,
      onActivity,
      onInput,
      clipboardEnabled,
      onClipboardRequest,
      focusOnConnect,
      adaptCodexPalette,
    );
    return { session, states, container, socket: FakeWebSocket.instances.at(-1)! };
  }

  /** The binary (typed input) frames the session has sent. */
  function binaryFrames(socket: FakeWebSocket) {
    return socket.sent.filter((frame) => typeof frame !== "string");
  }

  it("visibly refuses disconnected typing and pasting, and never replays them on open", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("disconnected");
    const { session, socket } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    term.paste("pasted text");
    expect(notice).toHaveBeenCalledOnce();
    term.input("dangerous command");
    term.input("\r");
    expect(notice).toHaveBeenCalledOnce();
    expect(notice).toHaveBeenCalledWith(expect.stringContaining("input was not sent"), {
      id: "terminal-input-refused",
    });
    expect(socket.sent).toEqual([]);
    socket.open();
    expect(binaryFrames(socket)).toEqual([]);
    term.input("pwd");
    expect(binaryFrames(socket)).toEqual([new TextEncoder().encode("pwd")]);
    socket.close();
    socket.emit("close", { code: 1006, reason: "connection lost" });
    expect(notice).toHaveBeenCalledWith(expect.stringContaining("Delivery may be incomplete"), {
      id: "terminal-input-uncertain",
    });
    term.input("new command");
    expect(notice).toHaveBeenCalledTimes(3);
    session.dispose();
    // Another terminal's attempt shows it under the same toast id.
    const next = makeSession();
    (next.session as unknown as { term: Terminal }).term.input("other");
    expect(notice).toHaveBeenCalledTimes(4);
    expect(notice).toHaveBeenLastCalledWith(expect.stringContaining("input was not sent"), {
      id: "terminal-input-refused",
    });
    next.session.dispose();
    notice.mockRestore();
  });

  it("warns again after a connection that accepted no typing closes", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("disconnected");
    const { session, socket } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    term.input("before open");
    expect(notice).toHaveBeenCalledOnce();
    socket.open();
    socket.close();
    socket.emit("close", { code: 1006, reason: "connection lost" });
    term.input("after close");
    expect(notice).toHaveBeenCalledTimes(2);
    expect(binaryFrames(socket)).toEqual([]);
    session.dispose();
    notice.mockRestore();
  });

  it("refuses a Shift+Enter typed while disconnected and sends it once open", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("disconnected");
    const { session, container, socket } = makeSession();
    const shiftEnter = () =>
      container.querySelector("textarea")!.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          shiftKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    shiftEnter();
    expect(notice).toHaveBeenCalledOnce();
    expect(notice).toHaveBeenCalledWith(expect.stringContaining("input was not sent"), {
      id: "terminal-input-refused",
    });
    expect(socket.sent).toEqual([]);
    socket.open();
    shiftEnter();
    expect(binaryFrames(socket)).toEqual([new TextEncoder().encode(SHIFT_ENTER_CSI_U)]);
    session.dispose();
    notice.mockRestore();
  });

  it("warns about a write racing disconnect without replaying it", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("uncertain");
    const { session, socket } = makeSession();
    socket.open();
    const send = vi.spyOn(socket, "send").mockImplementation(() => {
      socket.readyState = FakeWebSocket.CLOSED;
      throw new Error("socket closed during write");
    });
    const term = (session as unknown as { term: Terminal }).term;
    expect(() => term.input("command\r")).not.toThrow();
    expect(send).toHaveBeenCalledOnce();
    expect(notice).toHaveBeenCalledWith(expect.stringContaining("Delivery may be incomplete"), {
      id: "terminal-input-uncertain",
    });
    // The socket's own close follows; it neither warns again nor resends.
    socket.emit("close", { code: 1006, reason: "connection lost" });
    expect(notice).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledOnce();
    send.mockRestore();
    session.dispose();
    notice.mockRestore();
  });

  it("does not flag typed input when the terminal ends deliberately", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("ended");
    const { session, socket } = makeSession();
    socket.open();
    const term = (session as unknown as { term: Terminal }).term;
    term.input("exit\r");
    expect(binaryFrames(socket)).toEqual([new TextEncoder().encode("exit\r")]);
    socket.close();
    socket.emit("close", { code: 1000, reason: "" });
    expect(notice).not.toHaveBeenCalled();
    session.dispose();
    notice.mockRestore();
  });

  it("does not flag typed input when the view disposes the terminal", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("disposed");
    const { session, socket } = makeSession();
    socket.open();
    (session as unknown as { term: Terminal }).term.input("ls\r");
    session.dispose();
    // The browser still fires close after dispose's ws.close(); nothing hears it.
    socket.emit("close", { code: 1005, reason: "" });
    expect(notice).not.toHaveBeenCalled();
    notice.mockRestore();
  });

  it("does not flag input once output has come back after it", () => {
    const notice = vi.spyOn(toast, "warning").mockReturnValue("echoed");
    const { session, socket } = makeSession();
    socket.open();
    const term = (session as unknown as { term: Terminal }).term;
    term.input("pwd\r");
    const bytes = new TextEncoder().encode("pwd\r\n/home\r\n");
    const data = new ArrayBuffer(bytes.length);
    new Uint8Array(data).set(bytes);
    socket.emit("message", { data });
    socket.close();
    socket.emit("close", { code: 1006, reason: "connection lost" });
    expect(notice).not.toHaveBeenCalled();
    session.dispose();
    notice.mockRestore();
  });

  it("reports 'connected' and sends an initial resize on socket open", () => {
    // WHY: the open handler must push a resize frame before the user sees the
    // default 80x24, then surface kind:"connected" to React. readyState is
    // OPEN by the time sendResize runs, so a JSON resize control frame is sent.
    // The container says the same size in cells, for layouts that measure in cells.
    const { states, container, socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const resizes = () =>
      socket.sent
        .filter((m): m is string => typeof m === "string" && m.includes('"type":"resize"'))
        .map((m) => JSON.parse(m) as { cols: number; rows: number });
    const saidSize = () => ({
      cols: Number(container.dataset.terminalCols),
      rows: Number(container.dataset.terminalRows),
    });
    expect(container.dataset.terminalCols).toBeUndefined();

    socket.open();

    expect(states.at(-1)).toEqual({ kind: "connected" });
    expect(resizes()).toHaveLength(1);
    // Both carry xterm's own fitted size, not just the same size as each other.
    expect(resizes()[0]).toMatchObject({ cols: term.cols, rows: term.rows });
    expect(saidSize()).toEqual({ cols: term.cols, rows: term.rows });
    expect(container.dataset.terminalFitReserveWidth).toBe(String(terminalFitReserveWidth(term)));

    // A later refit to another size sends it and says it on the container too.
    (session as unknown as { fit: { fit: () => void } }).fit.fit = () => term.resize(97, 31);
    FakeResizeObserver.instances[0]!.cb();
    expect(resizes().at(-1)).toMatchObject({ cols: 97, rows: 31 });
    expect(saidSize()).toEqual({ cols: 97, rows: 31 });
    session.dispose();
  });

  it.each([
    [
      "its socket closes",
      (socket: FakeWebSocket) => socket.emit("close", { code: 1006, reason: "" }),
    ],
    ["it's disposed", (_socket: FakeWebSocket, session: TerminalSession) => session.dispose()],
  ])("stops saying a fitted size once %s", (_case, end) => {
    const { container, socket, session } = makeSession();
    socket.open();
    expect(container.dataset.terminalCols).toBeDefined();

    end(socket, session);

    expect(container.dataset.terminalCols).toBeUndefined();
    expect(container.dataset.terminalRows).toBeUndefined();
    expect(container.dataset.terminalFitReserveWidth).toBeUndefined();
    session.dispose();
  });

  it("enables OSC 8 file links while keeping activation in the app handler", () => {
    const { session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;

    expect(term.options.linkHandler?.allowNonHttpProtocols).toBe(true);
    expect(term.options.linkHandler?.activate).toBeTypeOf("function");
    session.dispose();
  });

  it("reads screen rows with faint text blanked and stamps input and output", async () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    await new Promise<void>((resolve) => {
      term.write("❯ 漢字 typed \x1b[2mhint\x1b[22m", resolve);
    });

    const { rows, typedRows } = session.readScreen();
    expect(rows[0].trimEnd()).toBe("❯ 漢字 typed hint");
    expect(typedRows[0].trimEnd()).toBe("❯ 漢字 typed");
    const { inputAt, outputAt } = session.lastActivity();
    expect(inputAt).toBe(0);
    expect(outputAt).toBeGreaterThan(0);
    term.input("x");
    expect(session.lastActivity().inputAt).toBeGreaterThanOrEqual(outputAt);
    session.dispose();
  });

  describe("touch keys", () => {
    function sentInput(socket: FakeWebSocket) {
      return socket.sent.flatMap((frame) =>
        typeof frame === "string" ? [] : [new TextDecoder().decode(frame)],
      );
    }

    it("applies an armed Ctrl to the next typed character only", () => {
      const onInput = vi.fn();
      const { socket, session } = makeSession(undefined, onInput);
      const term = (session as unknown as { term: Terminal }).term;
      socket.open();
      const onUsed = vi.fn();
      session.armCtrl(onUsed);
      // Longer input, such as an escape sequence, is not the chord's letter.
      term.input("ls", true);
      expect(onUsed).not.toHaveBeenCalled();
      term.input("b", true);
      term.input("b", true);
      expect(sentInput(socket)).toEqual(["ls", "\x02", "b"]);
      expect(onUsed).toHaveBeenCalledOnce();
      expect(onInput).toHaveBeenCalledTimes(3);
      session.armCtrl(vi.fn());
      session.armCtrl(null);
      term.input("c", true);
      expect(sentInput(socket).at(-1)).toBe("c");
      session.dispose();
    });

    it("passes a one-character paste through and keeps Ctrl for the next typed character", async () => {
      const { socket, session } = makeSession();
      const term = (session as unknown as { term: Terminal }).term;
      const pasteEvent = (text: string) => {
        const event = new Event("paste", { bubbles: true, cancelable: true });
        Object.defineProperty(event, "clipboardData", { value: { getData: () => text } });
        return event;
      };
      socket.open();
      const onUsed = vi.fn();
      session.armCtrl(onUsed);
      term.textarea!.dispatchEvent(pasteEvent("c"));
      term.element!.dispatchEvent(pasteEvent("c"));
      session.pasteCommand("c", vi.fn(), { submit: true });
      await new Promise<void>((resolve) => {
        term.write("\x1b[?2004h", resolve);
      });
      term.textarea!.dispatchEvent(pasteEvent("c"));
      expect(onUsed).not.toHaveBeenCalled();
      term.input("b", true);
      expect(sentInput(socket)).toEqual(["c", "c", "c", "\r", "\x1b[200~c\x1b[201~", "\x02"]);
      expect(onUsed).toHaveBeenCalledOnce();
      session.dispose();
    });

    it("sends key bar keys as input, in the program's cursor key mode, disarming Ctrl", async () => {
      const onInput = vi.fn();
      const { socket, session } = makeSession(undefined, onInput);
      const term = (session as unknown as { term: Terminal }).term;
      socket.open();
      const onUsed = vi.fn();
      session.armCtrl(onUsed);
      session.sendTouchKey("escape");
      session.sendTouchKey("up");
      term.input("b", true);
      await new Promise<void>((resolve) => {
        term.write("\x1b[?1h", resolve);
      });
      session.sendTouchKey("up");
      expect(sentInput(socket)).toEqual(["\x1b", "\x1b[A", "b", "\x1bOA"]);
      expect(onUsed).not.toHaveBeenCalled();
      expect(onInput).toHaveBeenCalledTimes(4);
      session.dispose();
      session.sendTouchKey("tab");
      expect(sentInput(socket)).toHaveLength(4);
    });
  });

  it("gives emoji the two columns tmux and the TUIs give them, so redraws line up", async () => {
    // tmux holds the pane at these widths and the TUI positions its redraws by them.
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const widths = (texts: string[]) =>
      Promise.all(
        texts.map(
          (text) =>
            new Promise<[string, number]>((resolve) => {
              term.write(`\x1b[H\x1b[2K${text}`, () => resolve([text, term.buffer.active.cursorX]));
            }),
        ),
      );
    // Widths tmux 3.6a reports through #{cursor_x}, including VS16, skin tone, flag and ZWJ.
    const wide = ["😀", "✅", "⚡", "⚠️", "❤️", "👍🏽", "🇮🇳", "👨‍👩‍👧", "中"];
    expect(await widths(wide)).toEqual(wide.map((text) => [text, 2]));
    const narrow = ["a", "é", "─", "❯", "⏺"];
    expect(await widths(narrow)).toEqual(narrow.map((text) => [text, 1]));

    // A status update that moves to its column and rewrites the value in place.
    await new Promise<void>((resolve) => {
      term.write("\x1b[H\x1b[2K😀✅⚡ status: idle\x1b[1;16Hbusy", resolve);
    });
    expect(session.readScreen().rows[0].trimEnd()).toBe("😀✅⚡ status: busy");

    // Pane output frames can end inside a cluster, so send one code point per frame.
    for (const codePoint of "\x1b[H\x1b[2K⚠️❤️👍🏽🇮🇳👨‍👩‍👧 status: idle\x1b[1;20Hbusy") {
      const bytes = new TextEncoder().encode(codePoint);
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      socket.emit("message", { data });
    }
    await new Promise<void>((resolve) => {
      term.write("", resolve);
    });
    expect(session.readScreen().rows[0].trimEnd()).toBe("⚠️❤️👍🏽🇮🇳👨‍👩‍👧 status: busy");
    session.dispose();
  });

  describe("pasteCommand", () => {
    function inputFrames(socket: FakeWebSocket) {
      return socket.sent.flatMap((frame) =>
        typeof frame === "string" ? [] : [new TextDecoder().decode(frame)],
      );
    }

    it("pastes one line without Enter and refuses a disconnected socket", () => {
      const { socket, session } = makeSession();
      const onResult = vi.fn();
      session.pasteCommand("pwd", onResult);
      expect(onResult).toHaveBeenCalledExactlyOnceWith(
        "The shell is not connected. Nothing was sent.",
      );
      expect(inputFrames(socket)).toEqual([]);
      onResult.mockClear();
      socket.open();
      const cancel = session.pasteCommand("printf 'hello λ'\n", onResult);
      expect(inputFrames(socket)).toEqual(["printf 'hello λ'"]);
      expect(onResult).toHaveBeenCalledExactlyOnceWith(null);
      cancel();
      socket.close();
      session.pasteCommand("pwd", onResult);
      expect(inputFrames(socket)).toHaveLength(1);
      session.dispose();
    });

    it("presses Enter after the paste when submitting", async () => {
      const { socket, session } = makeSession();
      const term = (session as unknown as { term: Terminal }).term;
      const onResult = vi.fn();
      socket.open();
      session.pasteCommand("pwd\n", onResult, { submit: true });
      expect(inputFrames(socket)).toEqual(["pwd", "\r"]);
      session.pasteCommand("printf hello\npwd", onResult, { submit: true });
      await new Promise<void>((resolve) => {
        term.write("\x1b[?2004h", resolve);
      });
      expect(inputFrames(socket).slice(2)).toEqual(["\x1b[200~printf hello\rpwd\x1b[201~", "\r"]);
      expect(onResult).toHaveBeenCalledTimes(2);
      session.dispose();
    });

    it.each(["printf hello\npwd\n", "printf hello\r\npwd\r\n", "printf\t'hello'\n"])(
      "waits for bracketed paste and sends %j once without Enter",
      async (command) => {
        const { socket, session } = makeSession();
        const term = (session as unknown as { term: Terminal }).term;
        const onResult = vi.fn();
        socket.open();
        session.pasteCommand(command, onResult);
        expect(inputFrames(socket)).toEqual([]);
        expect(onResult).not.toHaveBeenCalled();
        await new Promise<void>((resolve) => {
          term.write("\x1b[?2004h", resolve);
        });
        const pasted = command.replace(/\r\n/g, "\n").replace(/\n$/, "").replaceAll("\n", "\r");
        expect(inputFrames(socket)).toEqual([`\x1b[200~${pasted}\x1b[201~`]);
        expect(onResult).toHaveBeenCalledExactlyOnceWith(null);
        await new Promise<void>((resolve) => {
          term.write("\x1b[?2004l\x1b[?2004h", resolve);
        });
        expect(inputFrames(socket)).toHaveLength(1);
        expect(onResult).toHaveBeenCalledOnce();
        session.dispose();
      },
    );

    it.each(["timeout", "cancel", "dispose"])(
      "cleans up pending input after %s without sending or replaying",
      async (outcome) => {
        vi.useFakeTimers();
        const { socket, session } = makeSession();
        const term = (session as unknown as { term: Terminal }).term;
        const onResult = vi.fn();
        try {
          socket.open();
          const cancel = session.pasteCommand("printf hello\npwd", onResult);
          if (outcome === "cancel") cancel();
          if (outcome === "dispose") session.dispose();
          await vi.advanceTimersByTimeAsync(4999);
          expect(onResult).not.toHaveBeenCalled();
          await vi.advanceTimersByTimeAsync(1);
          if (outcome === "timeout")
            expect(onResult).toHaveBeenCalledExactlyOnceWith(
              "The shell is not ready to safely paste this command. Nothing was sent.",
            );
          else expect(onResult).not.toHaveBeenCalled();
          if (outcome !== "dispose") {
            term.write("\x1b[?2004h");
            await vi.advanceTimersByTimeAsync(20);
          }
          expect(inputFrames(socket)).toEqual([]);
          expect(onResult).toHaveBeenCalledTimes(outcome === "timeout" ? 1 : 0);
        } finally {
          session.dispose();
          vi.useRealTimers();
        }
      },
    );

    it.each(["echo \x1b[201~\npwd", "pwd\r", "echo \x7f", "echo \x85"])(
      "rejects control characters in %j without sending",
      (command) => {
        const { socket, session } = makeSession();
        const onResult = vi.fn();
        socket.open();
        session.pasteCommand(command, onResult)();
        expect(onResult).toHaveBeenCalledExactlyOnceWith(
          "This command contains terminal control characters.",
        );
        expect(inputFrames(socket)).toEqual([]);
        session.dispose();
      },
    );
  });

  it("grabs keyboard focus on open when focusOnConnect is set", () => {
    // WHY: a foreground surface should claim the keyboard as it comes up.
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const focusSpy = vi.spyOn(term, "focus");

    socket.open();

    expect(focusSpy).toHaveBeenCalled();
    session.dispose();
  });

  it.each([false, true])(
    "updates cached Codex input and scrollback in both theme directions (starts dark: %s)",
    async (startsDark) => {
      const { socket, session } = makeSession(undefined, undefined, true, undefined, true, true);
      const term = (session as unknown as { term: Terminal }).term;
      session.setTheme(startsDark);
      socket.open();
      const bytes = new TextEncoder().encode(
        "\x1b[48;2;244;244;244mhistory\x1b[0m\r\n" +
          "output\r\n".repeat(30) +
          "\x1b[48;2;30;30;30munsent input\x1b[0m",
      );
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      socket.emit("message", { data });
      await new Promise<void>((resolve) => {
        term.write("", resolve);
      });
      const writes = vi.spyOn(term, "write");
      const frames = [...socket.sent];
      for (const isDark of [!startsDark, startsDark, !startsDark]) {
        session.setTheme(isDark);
        expect(term.options.theme?.extendedAnsi?.[239]).toBe(isDark ? "#2f3132" : "#f4f4f4");
        expect(term.buffer.active.getLine(0)?.getCell(0)?.isBgPalette()).toBe(true);
        expect(term.buffer.active.getLine(0)?.getCell(0)?.getBgColor()).toBe(255);
        expect(term.buffer.active.getLine(0)?.translateToString(true)).toBe("history");
        const input = term.buffer.active.getLine(
          term.buffer.active.baseY + term.buffer.active.cursorY,
        );
        expect(input?.translateToString(true)).toBe("unsent input");
        expect(input?.getCell(0)?.getBgColor()).toBe(255);
        expect(socket.sent).toEqual(frames);
        expect(socket.closed).toBe(false);
      }
      expect(writes).not.toHaveBeenCalled();
      expect(FakeWebSocket.instances).toHaveLength(1);
      session.dispose();
    },
  );

  it.each([
    {
      name: "light truecolor",
      startsDark: false,
      stripe: "48;2;244;244;244",
      selected: "48;2;224;224;224",
      stripeIndex: 255,
      selectedIndex: 254,
    },
    {
      name: "light 256-color",
      startsDark: false,
      stripe: "48;5;255",
      selected: "48;5;254",
      stripeIndex: 255,
      selectedIndex: 254,
    },
    {
      name: "dark truecolor",
      startsDark: true,
      stripe: "48;2;31;33;35",
      selected: "48;2;47;49;50",
      stripeIndex: 253,
      selectedIndex: 255,
    },
    {
      name: "dark 256-color",
      startsDark: true,
      stripe: "48;5;234",
      selected: "48;5;236",
      stripeIndex: 253,
      selectedIndex: 255,
    },
  ])("recolors cached $name picker rows without merging their shades", async (fixture) => {
    const { socket, session } = makeSession(undefined, undefined, true, undefined, true, true);
    const term = (session as unknown as { term: Terminal }).term;
    session.setTheme(fixture.startsDark);
    socket.open();
    const bytes = new TextEncoder().encode(
      `\x1b[${fixture.stripe}mother session\x1b[0m\r\n` +
        `\x1b[${fixture.selected}mselected session\x1b[0m`,
    );
    const data = new ArrayBuffer(bytes.length);
    new Uint8Array(data).set(bytes);
    socket.emit("message", { data });
    await new Promise<void>((resolve) => {
      term.write("", resolve);
    });
    const writes = vi.spyOn(term, "write");
    const frames = [...socket.sent];
    const expectedColors: Record<number, { light: string; dark: string }> = {
      253: { light: "#fafafa", dark: "#1f2123" },
      254: { light: "#e0e0e0", dark: "#464849" },
      255: { light: "#f4f4f4", dark: "#2f3132" },
    };
    for (const isDark of [fixture.startsDark, !fixture.startsDark, fixture.startsDark]) {
      session.setTheme(isDark);
      const stripe = term.buffer.active.getLine(0);
      const selected = term.buffer.active.getLine(1);
      expect(stripe?.translateToString(true)).toBe("other session");
      expect(selected?.translateToString(true)).toBe("selected session");
      expect(stripe?.getCell(0)?.isBgPalette()).toBe(true);
      expect(selected?.getCell(0)?.isBgPalette()).toBe(true);
      expect(stripe?.getCell(0)?.getBgColor()).toBe(fixture.stripeIndex);
      expect(selected?.getCell(0)?.getBgColor()).toBe(fixture.selectedIndex);
      const stripeColor = term.options.theme?.extendedAnsi?.[fixture.stripeIndex - 16];
      const selectedColor = term.options.theme?.extendedAnsi?.[fixture.selectedIndex - 16];
      expect(stripeColor).toBe(expectedColors[fixture.stripeIndex][isDark ? "dark" : "light"]);
      expect(selectedColor).toBe(expectedColors[fixture.selectedIndex][isDark ? "dark" : "light"]);
      expect(stripeColor).not.toBe(selectedColor);
    }
    expect(writes).not.toHaveBeenCalled();
    expect(socket.sent).toEqual(frames);
    expect(socket.closed).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(1);
    session.dispose();
  });

  it("leaves non-Codex terminal colors unchanged", async () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const bytes = new TextEncoder().encode("\x1b[48;2;244;244;244mtext");
    const data = new ArrayBuffer(bytes.length);
    new Uint8Array(data).set(bytes);
    socket.emit("message", { data });
    await new Promise<void>((resolve) => {
      term.write("", resolve);
    });
    session.setTheme(true);
    expect(term.buffer.active.getLine(0)?.getCell(0)?.isBgRGB()).toBe(true);
    expect(term.buffer.active.getLine(0)?.getCell(0)?.getBgColor()).toBe(0xf4f4f4);
    expect(term.options.theme?.extendedAnsi).toBeUndefined();
    session.dispose();
  });

  it("does not grab focus on open when focusOnConnect is false", () => {
    // WHY: the workspace-rail shell connects in the background on a session
    // switch — it must not yank focus off the chat composer.
    const { socket, session } = makeSession(undefined, undefined, true, undefined, false);
    const term = (session as unknown as { term: Terminal }).term;
    const focusSpy = vi.spyOn(term, "focus");

    socket.open();

    expect(focusSpy).not.toHaveBeenCalled();
    session.dispose();
  });

  it("does not re-send a resize when the fitted size is unchanged", () => {
    // WHY: the WS-open handler and the ResizeObserver both drive sendResize on
    // mount, and jsdom's fit() yields a stable size, so without deduping the
    // control transport would receive a redundant refresh-client -C. Drive the
    // observer callback (the real re-fit path) after open and assert exactly
    // one resize frame total.
    const { socket, session } = makeSession();
    const observer = FakeResizeObserver.instances[0];

    socket.open(); // first (and only distinct) resize
    observer.cb(); // same size → must be deduped
    observer.cb();

    const resizeFrames = socket.sent.filter(
      (m) => typeof m === "string" && m.includes('"type":"resize"'),
    );
    expect(resizeFrames).toHaveLength(1);
    session.dispose();
  });

  it("surfaces close code + reason and error transitions", () => {
    // WHY: the closed variant carries the WS code so consumers can tell a
    // deliberate close from a transport drop; the error handler maps to
    // kind:"error".
    const { states, socket, session } = makeSession();

    socket.emit("close", { reason: "", code: 1006 });
    expect(states.at(-1)).toEqual({ kind: "closed", reason: "code 1006", code: 1006 });

    socket.emit("error", {});
    expect(states.at(-1)).toEqual({ kind: "error" });
    session.dispose();
  });

  it("scrolls the scrollback when a finger drags down over the terminal", () => {
    // WHY: xterm has no touch handling of its own, so on a phone the
    // scrollback used to be unreachable by touch — the view stayed pinned to
    // the live bottom. The session must translate a one-finger downward drag
    // into scrollLines and claim the gesture from the browser.
    const { session, container } = makeSession();
    // jsdom has no layout, so feed the grid geometry the handler measures.
    (session as unknown as { screenMetrics: () => WheelScreenMetrics }).screenMetrics = () => ({
      left: 0,
      top: 0,
      cellWidth: 8,
      cellHeight: 16,
      cols: 80,
      rows: 24,
    });
    const term = (session as unknown as { term: Terminal }).term;
    const scrollSpy = vi.spyOn(term, "scrollLines");

    const touchEvent = (type: string, points: { clientX: number; clientY: number }[]) => {
      // jsdom lacks a TouchEvent constructor; a plain Event with a touches
      // list exercises the same listener path.
      const ev = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperty(ev, "touches", { value: points });
      container.dispatchEvent(ev);
      return ev;
    };

    touchEvent("touchstart", [{ clientX: 100, clientY: 100 }]);
    // Finger moves down 64px (past the slop gate) over 16px cells = 4 lines
    // of older content, including the pre-slop travel.
    const move = touchEvent("touchmove", [{ clientX: 100, clientY: 164 }]);

    expect(scrollSpy).toHaveBeenCalledWith(-4);
    expect(move.defaultPrevented).toBe(true);

    // Lifting the finger resets the drag: a later move without a start is
    // ignored rather than jumping the view.
    touchEvent("touchend", []);
    scrollSpy.mockClear();
    touchEvent("touchmove", [{ clientX: 100, clientY: 300 }]);
    expect(scrollSpy).not.toHaveBeenCalled();

    // Sub-slop jitter (a tap or the start of a long-press) stays with the
    // browser: nothing scrolls and the default isn't prevented.
    touchEvent("touchstart", [{ clientX: 100, clientY: 100 }]);
    const jitter = touchEvent("touchmove", [{ clientX: 102, clientY: 103 }]);
    expect(scrollSpy).not.toHaveBeenCalled();
    expect(jitter.defaultPrevented).toBe(false);
    touchEvent("touchend", []);

    // A dominantly horizontal drag is abandoned to the browser — even when
    // the finger later moves vertically in the same gesture.
    touchEvent("touchstart", [{ clientX: 100, clientY: 100 }]);
    touchEvent("touchmove", [{ clientX: 160, clientY: 110 }]);
    touchEvent("touchmove", [{ clientX: 160, clientY: 200 }]);
    expect(scrollSpy).not.toHaveBeenCalled();
    session.dispose();
  });

  it("writes inbound binary frames through xterm's ordered queue and fires onActivity", () => {
    // WHY: ArrayBuffer message frames are raw pane bytes — they must reach the
    // terminal through xterm's ordered public write queue and trigger the
    // best-effort activity signal. Bypassing that queue can replay already-
    // parsed ANSI chunks and corrupt cursor state.
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onActivity = vi.fn();
    const { socket, session } = makeSession(onActivity);
    const term = (session as unknown as { term: Terminal }).term;
    const writeSpy = vi.spyOn(term, "write");

    // Build the buffer from the global ArrayBuffer the source's
    // `instanceof ArrayBuffer` check sees — a TextEncoder's buffer comes from
    // Node's realm and fails that check under jsdom.
    const data = new ArrayBuffer(5);
    new Uint8Array(data).set([104, 101, 108, 108, 111]); // "hello"
    socket.emit("message", { data });
    expect(writeSpy).toHaveBeenCalledWith(expect.any(Uint8Array));
    expect(onActivity).toHaveBeenCalledTimes(1);

    socket.emit("message", { data: "text frame" });
    expect(onActivity).toHaveBeenCalledTimes(1); // unchanged — text ignored
    session.dispose();
  });

  it("finds text in the scrollback, newest match first, and steps through the matches", async () => {
    // Terminal output is drawn on a canvas, so the page's own find can't see it.
    const { session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    await new Promise<void>((resolve) => {
      term.write("build one\r\nnothing here\r\nbuild two\r\nbuild three\r\n", resolve);
    });
    const results: { index: number; count: number }[] = [];
    const stop = session.onFindResults((result) => results.push(result));
    const options = terminalSearchOptions(
      DEFAULT_FIND_OPTIONS,
      terminalFindColors("#ffffff", "#d4972a"),
    );

    session.find("build", options, "previous");
    expect(results.at(-1)).toEqual({ index: 2, count: 3 });
    expect(term.getSelection()).toBe("build");
    expect(term.getSelectionPosition()?.start.y).toBe(3);

    session.find("build", options, "previous");
    expect(results.at(-1)).toEqual({ index: 1, count: 3 });
    session.find("build", options, "next");
    session.find("build", options, "next");
    // Past the last match it wraps to the first.
    expect(results.at(-1)).toEqual({ index: 0, count: 3 });

    // Typing on keeps the selected match while it still matches.
    session.find("build o", options, "previous");
    expect(results.at(-1)).toEqual({ index: 0, count: 1 });
    expect(term.getSelectionPosition()?.start.y).toBe(0);

    session.find("missing", options, "previous");
    expect(results.at(-1)).toEqual({ index: -1, count: 0 });

    stop();
    session.clearFind();
    session.dispose();
    // A disposed session ignores find.
    expect(() => session.find("build", options, "next")).not.toThrow();
  });

  it("re-searches in place: the selected match stays as the view's find searches again", async () => {
    // The view re-searches on a changed query, option or theme, clearing first.
    const { session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    await new Promise<void>((resolve) => {
      term.write("build one\r\nbuild two\r\nbuild three\r\n", resolve);
    });
    const results: { index: number; count: number }[] = [];
    session.onFindResults((result) => results.push(result));
    const options = terminalSearchOptions(
      DEFAULT_FIND_OPTIONS,
      terminalFindColors("#ffffff", "#d4972a"),
    );
    session.find("build", options, "previous");
    session.find("build", options, "previous");
    expect(results.at(-1)).toEqual({ index: 1, count: 3 });

    // The same search again, a toggled option, and a theme's new match colors.
    const caseSensitive = terminalSearchOptions(
      { ...DEFAULT_FIND_OPTIONS, caseSensitive: true },
      terminalFindColors("#ffffff", "#d4972a"),
    );
    const darkColors = terminalSearchOptions(
      DEFAULT_FIND_OPTIONS,
      terminalFindColors("#0a0a0a", "#d4972a"),
    );
    for (const searchAgain of [options, caseSensitive, darkColors]) {
      session.clearFind();
      session.find("build", { ...searchAgain, incremental: true }, "previous");
      expect(results.at(-1)).toEqual({ index: 1, count: 3 });
    }
    expect(results.at(-1)).toEqual({ index: 1, count: 3 });
    expect(term.getSelectionPosition()?.start.y).toBe(1);
    session.dispose();
  });

  it("counts output that arrives during a search, and scrolls to a match above the screen", async () => {
    const { session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const write = (data: string) =>
      new Promise<void>((resolve) => {
        term.write(data, resolve);
      });
    // The first match scrolls off into the scrollback.
    await write(`build first\r\n${"filler\r\n".repeat(term.rows * 2)}build second\r\n`);
    const results: { index: number; count: number }[] = [];
    session.onFindResults((result) => results.push(result));
    const options = terminalSearchOptions(
      DEFAULT_FIND_OPTIONS,
      terminalFindColors("#ffffff", "#d4972a"),
    );
    session.find("build", options, "previous");
    expect(results.at(-1)).toEqual({ index: 1, count: 2 });

    // New matching output updates the count once it settles, keeping the selected match.
    await write("build third\r\n");
    // The addon re-counts 200 ms after output settles.
    await new Promise((resolve) => {
      setTimeout(resolve, 300);
    });
    expect(results.at(-1)).toEqual({ index: 1, count: 3 });

    // The first match is above the screen, so stepping to it scrolls up. jsdom has no layout
    // for xterm to scroll, so the scroll it asks for is what's checked.
    expect(term.buffer.active.viewportY).toBeGreaterThan(0);
    const scrollLines = vi.spyOn(term, "scrollLines");
    session.find("build", options, "previous");
    expect(results.at(-1)).toEqual({ index: 0, count: 3 });
    expect(term.getSelectionPosition()?.start.y).toBe(0);
    expect(scrollLines).toHaveBeenCalledTimes(1);
    expect(scrollLines.mock.calls[0]![0]).toBeLessThan(-term.rows);
    session.dispose();
  });

  it("does not trust raw pane OSC 52 clipboard writes", async () => {
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onClipboardRequest = vi.fn();
    const { session } = makeSession(undefined, undefined, true, onClipboardRequest);
    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 9000;
    const term = (session as unknown as { term: Terminal }).term;

    await new Promise<void>((resolve) => {
      term.write(`\x1b]52;;${btoa("pane output")}\x07`, resolve);
    });

    expect(onClipboardRequest).not.toHaveBeenCalled();
    session.dispose();
  });

  it.each([true, false])(
    "routes browser selections through consent without a recent-input requirement (bridge enabled: %s)",
    (clipboardEnabled) => {
      const onClipboardRequest = vi.fn();
      const { container, session } = makeSession(
        undefined,
        undefined,
        clipboardEnabled,
        onClipboardRequest,
      );
      const term = (session as unknown as { term: Terminal }).term;
      vi.spyOn(term, "getSelection").mockReturnValue("selected text");
      const setData = vi.fn();
      const copy = new Event("copy", { bubbles: true, cancelable: true });
      Object.defineProperty(copy, "clipboardData", { value: { setData } });
      const textarea = container.querySelector("textarea")!;
      const bypassConsent = vi.fn();
      textarea.addEventListener("copy", bypassConsent);

      textarea.dispatchEvent(copy);

      expect(copy.defaultPrevented).toBe(true);
      expect(bypassConsent).not.toHaveBeenCalled();
      expect(setData).not.toHaveBeenCalled();
      expect(onClipboardRequest).toHaveBeenCalledWith("selected text", copy);
      session.dispose();
    },
  );

  it("does not copy a browser selection without a consent handler", () => {
    const { container, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    vi.spyOn(term, "getSelection").mockReturnValue("selected text");
    const setData = vi.fn();
    const copy = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(copy, "clipboardData", { value: { setData } });

    container.querySelector("textarea")!.dispatchEvent(copy);

    expect(copy.defaultPrevented).toBe(true);
    expect(setData).not.toHaveBeenCalled();
    session.dispose();
  });

  it("leaves copying outside a terminal selection alone", () => {
    const onClipboardRequest = vi.fn();
    const { container, session } = makeSession(undefined, undefined, true, onClipboardRequest);
    const copy = new Event("copy", { bubbles: true, cancelable: true });

    container.dispatchEvent(copy);

    expect(copy.defaultPrevented).toBe(false);
    expect(onClipboardRequest).not.toHaveBeenCalled();
    session.dispose();
  });

  it("forwards validated clipboard frames only after recent input", () => {
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onClipboardRequest = vi.fn();
    const { socket, session } = makeSession(undefined, undefined, true, onClipboardRequest);
    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 9000;
    const encoded = btoa("copied text");

    socket.emit("message", {
      data: JSON.stringify({ type: "clipboard-write", encoding: "base64", data: encoded }),
    });
    expect(onClipboardRequest).toHaveBeenCalledWith("copied text");

    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 1000;
    socket.emit("message", {
      data: JSON.stringify({ type: "clipboard-write", encoding: "base64", data: encoded }),
    });
    socket.emit("message", { data: '{"type":"unknown"}' });
    expect(onClipboardRequest).toHaveBeenCalledTimes(1);
    session.dispose();
  });

  it("does not forward clipboard frames when the surface is disabled", () => {
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onClipboardRequest = vi.fn();
    const { socket, session } = makeSession(undefined, undefined, false, onClipboardRequest);
    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 9000;
    (session as unknown as { term: Terminal }).term.focus();

    socket.emit("message", {
      data: JSON.stringify({
        type: "clipboard-write",
        encoding: "base64",
        data: btoa("secret"),
      }),
    });
    expect(onClipboardRequest).not.toHaveBeenCalled();
    session.dispose();
  });

  it("stops answering the queries the runner lists as answered by tmux", async () => {
    // WHY: control mode forwards a pane's query after tmux has answered it, so
    // a second reply from here would reach the program as typed input.
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    const replies = () =>
      socket.sent.flatMap((frame) =>
        typeof frame === "string" ? [] : [new TextDecoder().decode(frame)],
      );
    const writePane = async (text: string) => {
      const bytes = new TextEncoder().encode(text);
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      socket.emit("message", { data });
      await new Promise<void>((resolve) => {
        term.write("", resolve);
      });
    };

    await writePane("\x1b[6n");
    expect(replies()).toEqual(["\x1b[1;1R"]);

    socket.emit("message", { data: JSON.stringify({ type: "tmux-replies", queries: ["dsr:6"] }) });
    await writePane("\x1b[6n\x1b[?6n");
    expect(replies()).toEqual(["\x1b[1;1R", "\x1b[?1;1R"]);
    session.dispose();
  });

  it("setTheme swaps the terminal theme without reconnecting", () => {
    // WHY: theme changes must not tear down the live WebSocket; the socket
    // stays the same instance after setTheme(true).
    const { socket, session } = makeSession();
    const before = socket;
    session.setTheme(true);
    expect(socket).toBe(before);
    expect(socket.closed).toBe(false);
    session.dispose();
  });

  it("draws in the colors it's given, and in the fixed colors without them", () => {
    const { session } = makeSession();
    const { term } = session as unknown as { term: Terminal };
    expect(term.options.theme).toEqual(terminalTheme(false));
    // The default palette's dark colors, which differ from the fixed ones.
    const colors = terminalSurfaceColors(true);
    session.setTheme(true, colors);
    expect(term.options.theme).toMatchObject({
      background: "#0e0b19",
      selectionForeground: colors.selectionForeground,
    });
    session.setTheme(true);
    expect(term.options.theme).toEqual(terminalTheme(true));
    session.dispose();
  });

  it("setFont re-fonts + refits in place, tolerating a down socket, no reconnect", () => {
    // WHY: a code-font change (Settings → Appearance) must re-font the LIVE
    // terminal — mutating options in place like setTheme, never tearing down the
    // WebSocket (xterm is a fixed-pixel widget that can't follow a CSS variable).
    const { socket, session } = makeSession();
    const { term } = session as unknown as { term: Terminal };

    // Socket-down (pre-open): setFont still applies the options and must not
    // throw or send — sendResize no-ops until the WS opens.
    session.setFont({ sizePx: 16, family: "", weight: 500 });
    expect(term.options.fontSize).toBe(16);
    expect(term.options.fontWeight).toBe(500);
    expect(socket.sent).toHaveLength(0);

    // Once open, setFont refits the grid (sendResize) so the new glyph cell size
    // reflows cols×rows, and applies a custom family with the mono fallback
    // appended (an uninstalled name degrades to mono, not a serif).
    socket.open();
    const before = socket;
    const sendResize = vi.spyOn(session as unknown as { sendResize: () => void }, "sendResize");
    session.setFont({ sizePx: 18, family: "Fira Code", weight: 500 });
    expect(sendResize).toHaveBeenCalledTimes(1);
    expect(term.options.fontSize).toBe(18);
    expect(term.options.fontFamily).toContain("Fira Code");
    expect(term.options.fontWeight).toBe(500);
    expect(term.options.fontWeightBold).toBe(800);
    // Same socket instance, still open — a re-font never reconnects.
    expect(socket).toBe(before);
    expect(socket.closed).toBe(false);
    session.dispose();
  });

  it("dispose is idempotent and tears down observer + socket once", () => {
    // WHY: the view disposes explicitly on every re-dial and a future React
    // upgrade would call the ref cleanup again — a second dispose must be a
    // safe no-op, not a double close.
    const { socket, session } = makeSession();
    const observer = FakeResizeObserver.instances[0];

    session.dispose();
    expect(socket.closed).toBe(true);
    expect(observer.disconnected).toBe(true);

    // Second call: no throw, socket already closed.
    socket.closed = false; // prove the second close() isn't invoked
    session.dispose();
    expect(socket.closed).toBe(false);
  });

  describe("sendUserInput / setInputTransform (extra-keys row seams)", () => {
    function extraKeyBinaryFrames(socket: FakeWebSocket): Uint8Array[] {
      // TextEncoder output comes from Node's realm, so `instanceof Uint8Array`
      // is false under jsdom; strings are the only other frame type.
      return socket.sent.filter((m): m is Uint8Array => typeof m !== "string");
    }

    it("sends a lone Esc as exactly one single-byte frame", () => {
      // WHY: the harness distinguishes Esc from Alt+key by the read boundary
      // (one WS frame = one tmux send-keys), so Esc must be its own frame —
      // never merged with a following key or split.
      const onInput = vi.fn();
      const { socket, session } = makeSession(undefined, onInput);
      socket.open();
      const before = extraKeyBinaryFrames(socket).length;

      session.sendUserInput("\x1b");

      const frames = extraKeyBinaryFrames(socket).slice(before);
      expect(frames).toHaveLength(1);
      expect(Array.from(frames[0])).toEqual([0x1b]);
      expect(onInput).toHaveBeenCalledTimes(1);
      session.dispose();
    });

    it("sends Alt+x as one two-byte frame", () => {
      const { socket, session } = makeSession();
      socket.open();
      const before = extraKeyBinaryFrames(socket).length;

      session.sendUserInput("\x1bx");

      const frames = extraKeyBinaryFrames(socket).slice(before);
      expect(frames).toHaveLength(1);
      expect(Array.from(frames[0])).toEqual([0x1b, 0x78]);
      session.dispose();
    });

    it("applies the input transform to typed data but not to sendUserInput", () => {
      // WHY: a sticky Ctrl rewrites the next typed character; row keys go out
      // via sendUserInput and must bypass the rewrite (no double-application).
      const { socket, session } = makeSession();
      const term = (session as unknown as { term: Terminal }).term;
      socket.open();
      const before = extraKeyBinaryFrames(socket).length;

      const transform = vi.fn((d: string) => (d === "c" ? "\x03" : d));
      session.setInputTransform(transform);
      term.input("c", true);
      session.sendUserInput("c");

      const frames = extraKeyBinaryFrames(socket).slice(before);
      expect(frames.map((f) => Array.from(f))).toEqual([[0x03], [0x63]]);
      expect(transform).toHaveBeenCalledTimes(1);

      // Clearing the transform restores the passthrough path.
      session.setInputTransform(null);
      term.input("c", true);
      expect(Array.from(extraKeyBinaryFrames(socket).at(-1)!)).toEqual([0x63]);
      session.dispose();
    });

    it("routes wheel mouse reports around the transform so they neither consume nor inherit it", async () => {
      // Capture the custom wheel handler at construction and drive it
      // directly — jsdom has no layout, so a dispatched WheelEvent never
      // reaches xterm's own listener.
      let wheelHandler: ((e: WheelEvent) => boolean) | undefined;
      vi.spyOn(Terminal.prototype, "attachCustomWheelEventHandler").mockImplementation(function (
        this: Terminal,
        handler,
      ) {
        wheelHandler = handler;
      });
      const { socket, session } = makeSession();
      const term = (session as unknown as { term: Terminal }).term;
      socket.open();
      // Any-motion mouse tracking with SGR encoding — the mode set a
      // mouse-aware TUI (Claude Code, OpenCode) uses.
      await new Promise<void>((resolve) => {
        term.write("\x1b[?1003h\x1b[?1006h", resolve);
      });
      vi.spyOn(
        session as unknown as { sgrMouseEncodingActive: () => boolean },
        "sgrMouseEncodingActive",
      ).mockReturnValue(true);
      vi.spyOn(
        session as unknown as { screenMetrics: () => unknown },
        "screenMetrics",
      ).mockReturnValue({ left: 0, top: 0, cellWidth: 8, cellHeight: 16, cols: 80, rows: 24 });
      const transform = vi.fn((d: string) => `T${d}`);
      session.setInputTransform(transform);
      const before = extraKeyBinaryFrames(socket).length;

      expect(wheelHandler).toBeDefined();
      const consumed = wheelHandler!({
        deltaY: -32,
        deltaMode: WheelEvent.DOM_DELTA_PIXEL,
        shiftKey: false,
        clientX: 4,
        clientY: 4,
        preventDefault: () => {},
      } as unknown as WheelEvent);

      expect(consumed).toBe(false);
      const frames = extraKeyBinaryFrames(socket).slice(before);
      expect(frames).toHaveLength(1);
      // Two whole lines → two raw SGR wheel-up reports, no "T" prefix.
      expect(new TextDecoder().decode(frames[0])).toBe("\x1b[<64;1;1M\x1b[<64;1;1M");
      expect(transform).not.toHaveBeenCalled();
      session.dispose();
    });

    it("sends nothing while the socket is not open", () => {
      // WHY: a reconnecting attach must not queue or throw.
      const onInput = vi.fn();
      const { socket, session } = makeSession(undefined, onInput);

      session.sendUserInput("\x1b");

      expect(socket.sent).toHaveLength(0);
      expect(onInput).toHaveBeenCalledTimes(1);
      session.dispose();
    });
  });

  it("observes the container for resize", () => {
    // WHY: layout changes (window resize, font load) must propagate a resize
    // frame, so the session must register a ResizeObserver on its container.
    const { container, session } = makeSession();
    const observer = FakeResizeObserver.instances[0];
    expect(observer.observed).toContain(container);
    session.dispose();
  });
});
