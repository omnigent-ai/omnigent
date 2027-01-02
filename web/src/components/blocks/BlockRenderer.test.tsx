// BlockRenderer dispatch wiring. The kind→component switch is easy
// to break by removing a case — neither the walker nor the
// individual card tests catch that. Drive it directly here.

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { RenderItem, ToolState } from "@/lib/renderItems";
import * as toolValue from "@/lib/toolValue";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { TooltipProvider } from "@/components/ui/tooltip";
import { TraceExpansionContext } from "@/components/ai-elements/TraceDisclosureTrigger";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { normalizeExplicitMathDelimiters } from "@/components/ai-elements/mathMarkdown";
import { BlockRenderer, mayDefineReferenceLink, rendersOnlyWorkedFold } from "./BlockRenderer";
import { FilePathAwareMessageResponse, linkDestinationParser } from "./ChatMarkdown";

afterEach(cleanup);

const FILE_VIEWER_NOOP = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: undefined,
  workspaceRoot: null,
  workspaceHome: null,
};

const renderMarkdownText = (text: string) =>
  render(
    <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
      <BlockRenderer
        items={[{ kind: "text", itemId: "t1", text, final: true }]}
        sessionStatus="idle"
      />
    </FileViewerContext.Provider>,
  );

describe("BlockRenderer dispatch", () => {
  it("draws an assistant text's vega-lite fence as a chart when charts are on", async () => {
    const spec =
      '{"data":{"values":[{"a":1}]},"mark":"point","encoding":{"x":{"field":"a","type":"quantitative"}}}';
    render(
      <CapabilitiesProvider
        info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { vega_lite_charts: true } }}
      >
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={[
              { kind: "text", itemId: "t1", text: `\`\`\`vega-lite\n${spec}\n\`\`\``, final: true },
            ]}
            sessionStatus="idle"
          />
        </FileViewerContext.Provider>
      </CapabilitiesProvider>,
    );

    expect(await screen.findByTestId("vega-lite-chart")).toBeInTheDocument();
  });

  it("renders a slash_command RenderItem via SlashCommandCard", () => {
    const items: RenderItem[] = [
      {
        kind: "slash_command",
        itemId: "sc_1",
        slashKind: "skill",
        name: "dev-productivity:simplify",
        arguments: "",
        output: null,
      },
    ];
    render(<BlockRenderer items={items} sessionStatus="idle" />);
    expect(screen.getByText("Skill")).toBeDefined();
    expect(screen.getByText("dev-productivity:simplify")).toBeDefined();
  });

  it("passes slashKind='command' through to the card prefix", () => {
    // Guards against the dispatch dropping the slashKind→kind prop;
    // removing the kind={item.slashKind} prop on the card would make
    // SlashCommandCard's destructure throw at render time.
    const items: RenderItem[] = [
      {
        kind: "slash_command",
        itemId: "sc_2",
        slashKind: "command",
        name: "effort",
        arguments: "high",
        output: null,
      },
    ];
    render(<BlockRenderer items={items} sessionStatus="idle" />);
    expect(screen.getByText("Command")).toBeDefined();
    expect(screen.getByText("effort")).toBeDefined();
  });

  it("renders a terminal_command input RenderItem via TerminalCommandCard", () => {
    const items: RenderItem[] = [
      {
        kind: "terminal_command",
        itemId: "tc_1",
        terminalKind: "input",
        input: "pwd",
        stdout: null,
        stderr: null,
      },
    ];
    render(<BlockRenderer items={items} sessionStatus="idle" />);
    const card = screen.getByTestId("terminal-command-card");
    expect(card.getAttribute("data-terminal-kind")).toBe("input");
    expect(screen.getByText("pwd")).toBeDefined();
  });

  it("renders a terminal_command output RenderItem via TerminalCommandCard", () => {
    const items: RenderItem[] = [
      {
        kind: "terminal_command",
        itemId: "tc_2",
        terminalKind: "output",
        input: null,
        stdout: "/home/user",
        stderr: "",
      },
    ];
    render(<BlockRenderer items={items} sessionStatus="idle" />);
    const card = screen.getByTestId("terminal-command-card");
    expect(card.getAttribute("data-terminal-kind")).toBe("output");
  });

  it("renders error diagnostics with local wrapping and preserved line breaks", () => {
    const message = [
      "Required terminal exited unexpectedly; the session runtime is no longer available.",
      "Lifecycle diagnostics:",
      "terminal: required-runtime:main",
      "command: runtime-worker (10 args; argv omitted because terminal args may contain secrets)",
      "cwd: /workspace/project",
      "last captured output:",
      "  - first diagnostic line",
      "  - second diagnostic line",
    ].join("\n");
    const items: RenderItem[] = [
      {
        kind: "error",
        itemId: null,
        source: "",
        code: "required_terminal_exited",
        message,
      },
    ];

    render(<BlockRenderer items={items} sessionStatus="idle" />);

    const toggle = screen.getByRole("button", { name: /terminal exited unexpectedly/i });
    const pill = toggle.parentElement!.parentElement as HTMLElement;
    expect(pill).toHaveClass("w-[560px]", "max-w-full");

    fireEvent.click(toggle);
    const expandedRegion = screen
      .getByTestId("error-message-content")
      .closest("section")?.parentElement;
    expect(expandedRegion).not.toBeNull();
    expect(expandedRegion).toHaveClass("min-w-0");
    expect(expandedRegion).toHaveClass("overflow-hidden");

    const messageNode = screen.getByTestId("error-message-content");
    expect(messageNode).toHaveClass("whitespace-pre-wrap");
    expect(messageNode).toHaveClass("break-words");
    expect(messageNode.textContent).toContain("Required terminal exited unexpectedly");
    expect(messageNode.textContent).not.toContain("terminal: required-runtime:main");

    fireEvent.click(screen.getByRole("button", { name: "View diagnostics" }));
    expect(screen.getByTestId("error-diagnostics-content").textContent).toContain(
      "terminal: required-runtime:main",
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Last captured output" }));
    expect(screen.getAllByTestId("error-diagnostics-content").at(-1)?.textContent).toContain(
      "  - first diagnostic line\n  - second diagnostic line",
    );
  });

  it("suppresses the runner's unavailable last-output diagnostics tab", () => {
    const items: RenderItem[] = [
      {
        kind: "error",
        itemId: null,
        source: "execution",
        code: "required_terminal_exited",
        message: [
          "Required terminal exited unexpectedly; the session runtime is no longer available.",
          "Terminal diagnostics:",
          "terminal: required-runtime:main",
          "Last captured terminal output: unavailable. The process exited before Omnigent captured a pane snapshot.",
        ].join("\n"),
      },
    ];

    render(<BlockRenderer items={items} sessionStatus="idle" />);
    fireEvent.click(screen.getByRole("button", { name: /terminal exited unexpectedly/i }));
    fireEvent.click(screen.getByRole("button", { name: "View diagnostics" }));
    expect(screen.queryByRole("tab", { name: "Last captured output" })).toBeNull();
    expect(screen.getByTestId("error-diagnostics-content")).toHaveTextContent(
      "terminal: required-runtime:main",
    );
  });

  it("renders a friendly failure card when the error is classified", () => {
    const items: RenderItem[] = [
      {
        kind: "error",
        itemId: null,
        source: "",
        code: "required_terminal_exited",
        title: "Claude Code can't run as root",
        cause:
          "The agent terminal exited immediately because Claude Code refuses the flag as root.",
        remediation: "Run the host as a non-root user (uid != 0).",
        message: "Claude Code can't run as root\n\nTerminal diagnostics:\ncommand: claude",
      },
    ];

    render(<BlockRenderer items={items} sessionStatus="idle" />);

    // Headline is the friendly title, not the raw code.
    expect(screen.getByText("Claude Code can't run as root")).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: /Claude Code can't run as root/i }));
    // Cause is shown in plain English.
    expect(screen.getByText(/refuses the flag as root/)).toBeDefined();
    // Remediation is surfaced.
    expect(screen.getByText(/Run the host as a non-root user/)).toBeDefined();
    // Raw diagnostics are folded away behind a nested disclosure.
    expect(screen.getByRole("button", { name: "View diagnostics" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    // The raw enum is NOT the visible headline.
    expect(screen.queryByText(/Error · required_terminal_exited/)).toBeNull();
  });

  it("forwards retryable errors once without inventing input replay", async () => {
    let resolveRetry: (() => void) | undefined;
    const onRetryError = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveRetry = resolve;
        }),
    );
    const item: Extract<RenderItem, { kind: "error" }> = {
      kind: "error",
      itemId: null,
      source: "execution",
      code: "required_terminal_exited",
      message: "Terminal stopped",
    };

    render(<BlockRenderer items={[item]} sessionStatus="idle" onRetryError={onRetryError} />);
    const retry = screen.getByRole("button", { name: "Resume session" });
    fireEvent.click(retry);
    fireEvent.click(retry);

    expect(onRetryError).toHaveBeenCalledTimes(1);
    expect(onRetryError).toHaveBeenCalledWith(item);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent(/^Reconnecting$/);
    expect(screen.queryByRole("button", { name: "Resume session" })).toBeNull();
    resolveRetry?.();
    await waitFor(() => {
      expect(screen.queryByRole("status")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
    });
  });

  it("dispatches a related disconnect through session recovery", async () => {
    const onRetryError = vi.fn(async () => {});
    const item: Extract<RenderItem, { kind: "error" }> = {
      kind: "error",
      itemId: "runner-error",
      source: "execution",
      code: "runner_error",
      message: "Runner setup failed.",
      relatedErrors: [
        {
          itemId: "runner-disconnected",
          source: "execution",
          code: "runner_disconnected",
          message: "Runner disconnected.",
        },
      ],
    };

    render(<BlockRenderer items={[item]} sessionStatus="idle" onRetryError={onRetryError} />);
    fireEvent.click(screen.getByRole("button", { name: "Resume session" }));

    await waitFor(() =>
      expect(onRetryError).toHaveBeenCalledWith({
        kind: "error",
        itemId: "runner-disconnected",
        source: "execution",
        code: "runner_disconnected",
        message: "Runner disconnected.",
      }),
    );
  });

  it("keeps rate-limit retry distinct from related session recovery", async () => {
    const onRetryError = vi.fn(async () => {});
    const item: Extract<RenderItem, { kind: "error" }> = {
      kind: "error",
      itemId: "rate-limit",
      source: "llm",
      code: "rate_limit_exceeded",
      message: "Rate limited.",
      relatedErrors: [
        {
          itemId: "runner-disconnected",
          source: "execution",
          code: "runner_disconnected",
          message: "Runner disconnected.",
        },
      ],
    };

    render(<BlockRenderer items={[item]} sessionStatus="idle" onRetryError={onRetryError} />);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(onRetryError).toHaveBeenCalledWith(item));
  });

  it("falls back to a code→sentence description for an unclassified failure", () => {
    const items: RenderItem[] = [
      {
        kind: "error",
        itemId: null,
        source: "",
        code: "runner_error",
        message: "",
      },
    ];

    render(<BlockRenderer items={items} sessionStatus="idle" />);

    // Even with an empty message, the known code reads as an English headline
    // instead of the raw enum.
    expect(screen.getByText("Something went wrong setting up the turn on the host.")).toBeDefined();
    expect(screen.queryByText(/runner_error/)).toBeNull();
  });

  it("treats a trailing reasoning item as streaming when sessionStatus is running", () => {
    const items: RenderItem[] = [
      { kind: "reasoning", itemId: null, text: "thinking", duration: undefined },
    ];
    render(<BlockRenderer items={items} sessionStatus="running" />);
    expect(screen.getByText("Thinking...")).toBeDefined();
  });

  it("does NOT treat a reasoning item as streaming when sessionStatus is idle", () => {
    const items: RenderItem[] = [
      { kind: "reasoning", itemId: null, text: "thinking", duration: undefined },
    ];
    render(<BlockRenderer items={items} sessionStatus="idle" />);
    expect(screen.queryByText("Thinking...")).toBeNull();
  });

  it("settles reasoning once and reuses its preview while the answer streams", () => {
    const firstLine = vi.spyOn(toolValue, "firstLine");
    onTestFinished(() => firstLine.mockRestore());
    const reply = (thought: string, answer?: string) => {
      const items: RenderItem[] = [
        { kind: "reasoning", itemId: null, text: thought, duration: undefined },
      ];
      if (answer) items.push({ kind: "text", itemId: "t1", text: answer, final: false });
      return <BlockRenderer items={items} sessionStatus="running" />;
    };
    const { rerender } = render(reply("Checking inputs"));
    expect(screen.getByText("Thinking...")).toBeInTheDocument();
    rerender(reply("Checking inputs", "Hello"));
    expect(screen.queryByText("Thinking...")).toBeNull();
    expect(firstLine).toHaveBeenCalledWith("Checking inputs");
    const trigger = screen.getByRole("button", { name: "Thinking: Checking inputs" });
    fireEvent.click(trigger);

    firstLine.mockClear();
    rerender(reply("Checking inputs", "Hello world"));
    expect(screen.getByText("Hello world")).toBeInTheDocument();
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(firstLine).not.toHaveBeenCalledWith("Checking inputs");

    rerender(reply("Checking outputs", "Hello world"));
    expect(trigger).toHaveTextContent("Thinking: Checking outputs");
  });

  it("hides a live turn's reasoning duration after assistant text arrives", () => {
    const items: RenderItem[] = [
      { kind: "reasoning", itemId: "live-reasoning", text: "", duration: 5 },
      { kind: "text", itemId: "live-text", text: "Partial answer", final: false },
    ];

    const { rerender } = render(
      <BlockRenderer items={items} sessionStatus="running" isLastAssistant showsWorking />,
    );

    expect(screen.queryByText(/Thought for \d/)).toBeNull();
    rerender(<BlockRenderer items={items} sessionStatus="idle" isLastAssistant />);
    expect(screen.getByText("Thought for 5.0 seconds")).toBeInTheDocument();
  });

  it("keeps an earlier turn settled while the next turn reasons", () => {
    const settledItems: RenderItem[] = [
      { kind: "reasoning", itemId: "settled-reasoning", text: "finished", duration: undefined },
      { kind: "text", itemId: "settled-text", text: "First answer", final: true },
    ];
    const liveItems: RenderItem[] = [
      { kind: "reasoning", itemId: "live-reasoning", text: "working", duration: undefined },
    ];

    render(
      <>
        <BlockRenderer items={settledItems} sessionStatus="running" />
        <BlockRenderer items={liveItems} sessionStatus="running" isLastAssistant showsWorking />
      </>,
    );

    expect(screen.getByRole("button", { name: "Thinking: finished" })).toBeInTheDocument();
    expect(screen.getAllByText("Thinking...")).toHaveLength(1);
  });

  it("renders settled assistant text in static markdown mode", () => {
    const { container } = renderMarkdownText("*settled");

    expect(screen.getByText("*settled")).toBeInTheDocument();
    expect(container.querySelector("em")).toBeNull();
  });

  it("keeps terminal-style • bullet lines on separate lines (remark-breaks)", () => {
    // Harnesses like Claude Code emit bullets as • characters single-newline
    // separated, which aren't markdown list markers. Without `breaks`,
    // CommonMark merges the lines into one paragraph; the terminal view shows
    // them line-separated, so the chat view must too.
    const { container } = renderMarkdownText("• first\n• second");

    expect(container.querySelectorAll("br").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/• first/)).toBeDefined();
    expect(screen.getByText(/• second/)).toBeDefined();
  });

  it("renders a streamed reply's markdown as written once it settles", () => {
    // Unclosed syntax is closed only while text streams, so a settled reply matches its reload.
    const view = (item: RenderItem, sessionStatus: "running" | "idle") => (
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={[item]} sessionStatus={sessionStatus} />
      </FileViewerContext.Provider>
    );
    const { container, rerender } = render(
      view(
        { kind: "text", itemId: "live:t1", text: "*settled", final: false, streamKey: "text#0" },
        "running",
      ),
    );
    expect(container.querySelector("em")).toHaveTextContent("settled");

    // The turn ends after its last delta already showed, so the text is unchanged.
    rerender(
      view(
        { kind: "text", itemId: "t1", text: "*settled", final: true, streamKey: "text#0" },
        "idle",
      ),
    );
    expect(container.querySelector("em")).toBeNull();
    expect(container).toHaveTextContent("*settled");
  });

  it.each([
    ["at the top level", "See [the docs][docs].\n\n[docs]: https://example.com/docs"],
    ["in a blockquote", "See [the docs][docs].\n\n> [docs]: https://example.com/docs"],
    [
      "in a blockquote inside a list item",
      "See [the docs][docs].\n\n10. q\n\n    > [docs]: https://example.com/docs",
    ],
    [
      "after CR line endings",
      "See [the docs][docs].\n\nNotes.\r\r[docs]: https://example.com/docs",
    ],
    ["with a caret-only label", "See [the docs][^].\n\n[^]: https://example.com/docs"],
  ])("resolves a settled streamed reply's reference link defined %s", (_where, text) => {
    // Streamed text stays in streaming mode, which renders each block alone, so a
    // reply with a link definition in another block settles into static mode.
    render(
      <TestProviders queryClient={new QueryClient()} fileViewerContext={FILE_VIEWER_NOOP}>
        <BlockRenderer
          items={[
            {
              kind: "text",
              itemId: "t1",
              text,
              final: true,
              streamKey: "text#0",
            },
          ]}
          sessionStatus="idle"
        />
      </TestProviders>,
    );

    expect(screen.getByRole("link", { name: "the docs" })).toHaveAttribute(
      "href",
      "https://example.com/docs",
    );
  });

  it("keeps a streamed reply's footnotes mounted as it settles", () => {
    // Streamdown keeps a message with footnotes in one block, so they need no static switch.
    const queryClient = new QueryClient();
    const view = (sessionStatus: "running" | "idle") => (
      <TestProviders queryClient={queryClient} fileViewerContext={FILE_VIEWER_NOOP}>
        <BlockRenderer
          items={[
            {
              kind: "text",
              itemId: "t1",
              text: "Claim.[^1]\n\n[^1]: A note.",
              final: sessionStatus === "idle",
              streamKey: "text#0",
            },
          ]}
          sessionStatus={sessionStatus}
        />
      </TestProviders>
    );
    const { container, rerender } = render(view("running"));
    const footnotes = container.querySelector("[data-footnotes]");
    expect(footnotes).toHaveTextContent("A note.");

    rerender(view("idle"));
    expect(container.querySelector("[data-footnotes]")).toBe(footnotes);
    expect(container.querySelector("[data-footnote-ref]")).toHaveTextContent("1");
  });

  it.each([
    ["a definition", "See [a][docs].\n\n[docs]: https://example.com", true],
    ["no space after the colon", "[docs]:/docs", true],
    ["an escaped bracket in the label", String.raw`[foo\]]: /url`, true],
    ["a definition in a list item", "- [docs]: https://example.com", true],
    ["a definition on a list item's continuation", "10. See [docs][].\n\n    [docs]: /url", true],
    ["a blockquote in a list item's continuation", "See [x][a].\n\n10. q\n\n    > [a]: /url", true],
    ["a label split across lines", "See [foo bar][].\n\n[foo\nbar]: /url", true],
    ["a label split across blockquote lines", "> [foo\n> bar]: /url", true],
    ["a split label whose first line ends in a backslash", "[foo\\\nbar]: /url", true],
    ["CR line endings", "See [docs][].\r\r[docs]: /docs", true],
    // Code isn't parsed: matching there only keeps the static rendering.
    ["a definition-like line in code", "```ini\n[docs]: x\n```", true],
    ["an unescaped bracket in the label", "[foo[bar]: text", false],
    ["a split label broken by a blank line", "[foo\n\nbar]: /url", false],
    ["a footnote definition", "[^1]: A note.", false],
    ["a caret-only label", "See [docs][^].\n\n[^]: https://example.com/docs", true],
    ["plain prose", "Done. There are two names in the file.", false],
  ])("mayDefineReferenceLink: %s", (_case, text, expected) => {
    expect(mayDefineReferenceLink(text)).toBe(expected);
  });

  it("scans long pathological text in linear time", () => {
    const started = performance.now();
    expect(mayDefineReferenceLink("`".repeat(64_000))).toBe(false);
    expect(mayDefineReferenceLink("[" + "a".repeat(64_000))).toBe(false);
    expect(mayDefineReferenceLink("[a\n".repeat(20_000))).toBe(false);
    expect(mayDefineReferenceLink(" ".repeat(64_000) + "x")).toBe(false);
    expect(mayDefineReferenceLink("[" + "\\".repeat(64_000) + "]")).toBe(false);
    expect(performance.now() - started).toBeLessThan(250);
  });

  it("uses streaming markdown mode only for the live trailing text item", () => {
    const items: RenderItem[] = [
      { kind: "text", itemId: "t1", text: "*settled", final: true },
      { kind: "text", itemId: "t2", text: "*streaming", final: false },
    ];
    const { container } = render(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={items} sessionStatus="running" />
      </FileViewerContext.Provider>,
    );

    const sections = container.querySelectorAll<HTMLElement>(
      '[data-testid="assistant-text-section"]',
    );
    expect(sections).toHaveLength(2);
    expect(sections[0]).toHaveTextContent("*settled");
    expect(sections[0]!.querySelector("em")).toBeNull();
    expect(sections[1]!.querySelector("em")).toHaveTextContent("streaming");
  });

  it("shows a non-persisted interruption notice only for a live native preview", () => {
    const view = (item: RenderItem) => (
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={[item]} sessionStatus="running" />
      </FileViewerContext.Provider>
    );
    const { rerender } = render(
      view({
        kind: "text",
        itemId: "live:m1",
        text: "Earlier text",
        final: true,
        previewInterrupted: true,
      }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Live output interrupted. Full response will appear when complete.",
    );
    expect(screen.getByTestId("assistant-text-section")).toHaveTextContent("Earlier text");

    rerender(view({ kind: "text", itemId: "ci_1", text: "Complete answer", final: true }));
    expect(screen.queryByTestId("stream-interruption-notice")).toBeNull();
  });

  it("adds subtle separation between adjacent assistant text items", async () => {
    const items: RenderItem[] = [
      { kind: "text", itemId: "t1", text: "First message.", final: true },
      { kind: "text", itemId: "t2", text: "Second **markdown** message.", final: true },
    ];

    const { container } = render(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={items} sessionStatus="idle" />
      </FileViewerContext.Provider>,
    );

    const sections = container.querySelectorAll<HTMLElement>(
      '[data-testid="assistant-text-section"]',
    );
    expect(sections).toHaveLength(2);
    expect(sections[0]!).not.toHaveClass("mt-2");
    expect(sections[1]!).toHaveClass("mt-2");
    expect(screen.getByText("First message.")).toBeDefined();
    expect(screen.getByText(/Second/)).toBeDefined();

    const strong = await screen.findByText("markdown", {
      selector: '[data-streamdown="strong"]',
    });
    expect(sections[1]!.contains(strong)).toBe(true);
  });

  it("does not add adjacent-text spacing across tool items", () => {
    // Keep the tool run expanded so both adjacent text sections can be
    // inspected together.
    const items: RenderItem[] = [
      { kind: "text", itemId: "t1", text: "Before tool.", final: true },
      {
        kind: "tool",
        itemId: "fc_1",
        execution: {
          name: "read_file",
          arguments: {},
          argsSummary: "",
          callId: "call_1",
          agentName: "test",
          executedBy: "server",
          output: "ok",
        },
        output: "ok",
        state: "output-available",
        startedAt: null,
        duration: undefined,
      },
      { kind: "text", itemId: "t2", text: "After tool.", final: true },
    ];

    const { container } = render(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={items} sessionStatus="running" />
      </FileViewerContext.Provider>,
    );

    const sections = container.querySelectorAll<HTMLElement>(
      '[data-testid="assistant-text-section"]',
    );
    expect(sections).toHaveLength(2);
    expect(sections[0]!).not.toHaveClass("mt-2");
    expect(sections[1]!).not.toHaveClass("mt-2");
  });

  it.each([false, true])(
    "shows only the live tool heading until opened, including for burst arrivals (notice after = %s)",
    (noticeAfter) => {
      const tool = (n: number, name = "Bash"): Extract<RenderItem, { kind: "tool" }> => ({
        kind: "tool",
        itemId: `fc_${n}`,
        execution: {
          name,
          arguments: { command: `echo ${n}` },
          argsSummary: "",
          callId: `c_${n}`,
          agentName: "nessie",
          executedBy: "server",
          output: String(n),
        },
        output: String(n),
        state: "output-available",
        startedAt: null,
        duration: 0.017,
      });
      const view = (calls: RenderItem[]) => (
        <MemoryRouter>
          <BlockRenderer
            items={[
              { kind: "text", itemId: "m0", text: "Dispatching.", final: true },
              ...calls,
              ...(noticeAfter
                ? [{ kind: "subagent_activity", itemId: "n1", data: {} } satisfies RenderItem]
                : []),
            ]}
            sessionStatus="running"
          />
        </MemoryRouter>
      );
      vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "performance"] });
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const calls = Array.from({ length: 6 }, (_, i) => tool(i + 1));
      const first = { ...calls[0]!, startedAt: performance.now() / 1000 };
      const { container, rerender } = render(
        view([{ ...first, state: "input-available", output: null, duration: undefined }]),
        { wrapper: TooltipProvider },
      );
      const heading = screen.getByRole("button");
      expect(heading).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByTitle("echo 1")).toBeNull();
      expect(screen.queryByTestId("running-dot")).toBeNull();
      fireEvent.click(heading);
      const firstRow = screen.getByTitle("echo 1");
      expect(within(firstRow).getByTestId("running-dot")).toBeVisible();
      rerender(view([first]));
      expect(screen.getByRole("button", { name: "Ran 1 shell command" })).toBe(heading);
      expect(within(firstRow).queryByTestId("running-dot")).toBeNull();
      act(() => vi.advanceTimersByTime(5_000));
      expect(firstRow).toHaveTextContent("17ms");
      fireEvent.click(heading);

      rerender(view(calls));
      expect(screen.getByRole("button", { name: "Ran 6 shell commands" })).toBe(heading);
      expect(screen.getByText("Ran 6 shell commands")).toHaveClass("motion-safe:shimmer");
      expect(screen.getAllByRole("button")).toEqual([heading]);

      fireEvent.click(heading);
      const rows = calls.map((_, i) => screen.getByTitle(`echo ${i + 1}`));
      expect(screen.getAllByRole("button")).toEqual([heading, ...rows]);
      expect(container.querySelector(".animate-spin")).toBeNull();
      fireEvent.click(rows[2]!);

      const nativeSearch: RenderItem = {
        kind: "native_tool",
        itemId: "native_search",
        toolType: "web_search",
        label: "Web search",
        data: {},
      };
      rerender(view([...calls, nativeSearch]));
      const mixedHeading = screen.getByRole("button", {
        name: "Ran 6 shell commands, ran 1 search",
      });
      expect(mixedHeading).toBe(heading);
      expect(mixedHeading).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByTitle("echo 3")).toBe(rows[2]);
      expect(rows[2]).toHaveAttribute("aria-expanded", "true");
      expect(rows[2]).toHaveTextContent("17ms");
      expect(screen.getByText("Web search")).toBeVisible();

      const fileRead: RenderItem = {
        ...tool(7),
        execution: { ...tool(7).execution, name: "Read", arguments: { file_path: "notes.md" } },
        output: null,
        state: "input-available",
        duration: undefined,
      };
      const laterRun = [tool(9, "sys_session_send"), fileRead];
      const parallelCall = tool(8);
      const pending = { ...parallelCall, state: "input-available", output: null } as const;
      rerender(view([...calls, nativeSearch, pending, ...laterRun]));
      expect(within(heading).getByText(/shell commands/)).toHaveClass("motion-safe:shimmer");
      expect(screen.getByTitle("echo 3")).toBe(rows[2]);
      expect(rows[2]).toHaveAttribute("aria-expanded", "true");

      rerender(view([...calls, nativeSearch, parallelCall, ...laterRun]));
      expect(within(heading).getByText(/shell commands/)).not.toHaveClass("motion-safe:shimmer");
      expect(screen.getByTitle("echo 3")).toBe(rows[2]);
      expect(rows[2]).toHaveAttribute("aria-expanded", "true");
      expect(heading).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByRole("button", { name: "Reading 1 file" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.getByText("Reading 1 file")).toHaveClass("motion-safe:shimmer");
      expect(screen.queryByText("notes.md")).toBeNull();
    },
  );

  describe("settled-turn process fold (Worked row)", () => {
    const tool = (n: number, name = `tool_${n}`, output = "ok"): RenderItem => ({
      kind: "tool",
      itemId: `fc_${n}`,
      execution: {
        name,
        arguments: {},
        argsSummary: "",
        callId: `c_${n}`,
        agentName: "nessie",
        executedBy: "server",
        output,
      },
      output,
      state: "output-available",
      startedAt: null,
      duration: undefined,
    });

    it("keeps an assistant message visible before a folded tool run", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Planning the run.", final: true },
        tool(1, "Bash"),
        tool(2, "Bash"),
        tool(3),
        tool(4),
        tool(5),
        { kind: "text", itemId: "m1", text: "All done here.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByText("Worked")).toBeDefined();
      // A completed assistant message may already be the answer.
      expect(screen.getByText("All done here.")).toBeDefined();
      expect(screen.getByText("Planning the run.")).toBeDefined();
      expect(screen.queryByText(/Ran 2 shell commands/)).toBeNull();

      fireEvent.click(screen.getByText("Worked"));
      const runLabel = screen.getByText("Ran 2 shell commands, called 3 other tools");
      const runTrigger = runLabel.closest("button");
      expect(runTrigger?.firstElementChild).toBe(runLabel);
      expect(runTrigger?.lastElementChild?.tagName.toLowerCase()).toBe("svg");
      expect(runTrigger).toHaveClass("text-ui");
      expect(runTrigger).not.toHaveClass("text-sm");
      fireEvent.click(runTrigger!);
      const individualToolTrigger = screen.getByText("Tool 3").closest("button");
      expect(individualToolTrigger).toHaveClass("text-sm");
      // The answer remains visible after expansion too.
      expect(screen.getByText("All done here.")).toBeDefined();
    });

    it("keeps the answer and follow-up in order around separate work runs", () => {
      const items: RenderItem[] = [
        {
          kind: "reasoning",
          itemId: "r0",
          text: "Considering the request.\n\nChecking the inputs.",
          duration: 4,
        },
        tool(1, "Bash"),
        { kind: "text", itemId: "m0", text: "Here is the substantive answer.", final: true },
        tool(2, "Agent"),
        { kind: "text", itemId: "m1", text: "Quick tick: the check passed.", final: true },
      ];
      render(<BlockRenderer items={items} sessionStatus="idle" workedForS={128} />);

      const folds = screen.getAllByRole("button", { name: "Worked" });
      const answer = screen.getByText("Here is the substantive answer.");
      const followUp = screen.getByText("Quick tick: the check passed.");
      expect(folds).toHaveLength(2);
      expect(folds[0]).toHaveAttribute("aria-expanded", "false");
      expect(folds[1]).toHaveAttribute("aria-expanded", "false");
      expect(
        folds[0]!.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        answer.compareDocumentPosition(folds[1]!) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        folds[1]!.compareDocumentPosition(followUp) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(screen.queryByText("Checking the inputs.")).toBeNull();
      fireEvent.click(folds[0]!);
      expect(folds[0]).toHaveAttribute("aria-expanded", "true");
      expect(folds[1]).toHaveAttribute("aria-expanded", "false");
      expect(screen.getByText("Ran 1 shell command")).toBeDefined();
      fireEvent.click(screen.getByRole("button", { name: "Thinking: Considering the request." }));
      expect(screen.getByText("Checking the inputs.")).toBeDefined();
      fireEvent.click(folds[1]!);
      expect(folds[0]).toHaveAttribute("aria-expanded", "true");
      expect(folds[1]).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByText("Called 1 tool")).toBeDefined();
      expect(answer).toBeVisible();
      expect(followUp).toBeVisible();
    });

    it("starts a response containing a user interjection expanded", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Checking.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "No conflict.", final: true },
        tool(2, "Bash"),
        { kind: "text", itemId: "m2", text: "Merged.", final: true },
      ];
      render(<BlockRenderer items={items} sessionStatus="idle" defaultExpanded />);

      const folds = screen.getAllByRole("button", { name: "Worked" });
      expect(folds).toHaveLength(2);
      for (const fold of folds) expect(fold).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByText("Checking.")).toBeDefined();
      expect(screen.getByText("No conflict.")).toBeDefined();
      expect(screen.getByText("Merged.")).toBeDefined();

      fireEvent.click(folds[0]!);
      expect(folds[0]).toHaveAttribute("aria-expanded", "false");
      expect(folds[1]).toHaveAttribute("aria-expanded", "true");
      fireEvent.click(folds[1]!);
      expect(folds[1]).toHaveAttribute("aria-expanded", "false");
      expect(screen.getByText("No conflict.")).toBeDefined();
      expect(screen.getByText("Merged.")).toBeDefined();
    });

    it("honors late interjection detection without overriding a user collapse", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Checking.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "No conflict.", final: true },
        tool(2, "Bash"),
        { kind: "text", itemId: "m2", text: "Merged.", final: true },
      ];
      const view = render(<BlockRenderer items={items} sessionStatus="idle" />);
      const folds = screen.getAllByRole("button", { name: "Worked" });
      expect(folds).toHaveLength(2);
      for (const fold of folds) expect(fold).toHaveAttribute("aria-expanded", "false");

      view.rerender(<BlockRenderer items={items} sessionStatus="idle" defaultExpanded />);
      for (const fold of folds) expect(fold).toHaveAttribute("aria-expanded", "true");

      fireEvent.click(folds[0]!);
      expect(folds[0]).toHaveAttribute("aria-expanded", "false");
      expect(folds[1]).toHaveAttribute("aria-expanded", "true");
      view.rerender(<BlockRenderer items={items} sessionStatus="idle" defaultExpanded />);
      expect(folds[0]).toHaveAttribute("aria-expanded", "false");
      expect(folds[1]).toHaveAttribute("aria-expanded", "true");
    });

    it("labels the Worked row with the turn duration when provided", () => {
      const items: RenderItem[] = [
        tool(1),
        { kind: "text", itemId: "m1", text: "Done.", final: true },
      ];
      render(<BlockRenderer items={items} sessionStatus="idle" workedForS={106} />);
      expect(screen.getByText("Worked for 1m 46s")).toBeDefined();
    });

    it("uses a compact accessible trigger and pins expanded work to a vertical line", () => {
      const items: RenderItem[] = [
        tool(1),
        { kind: "text", itemId: "m1", text: "Done.", final: true },
      ];
      render(<BlockRenderer items={items} sessionStatus="idle" />);

      const trigger = screen.getByRole("button", { name: "Worked" });
      expect(trigger).toHaveAttribute("type", "button");
      expect(trigger).toHaveAttribute("aria-expanded", "false");
      expect(trigger).toHaveClass("gap-1", "py-1");
      expect(trigger).toHaveClass("text-ui");
      expect(trigger).not.toHaveClass("text-sm");
      expect(trigger).not.toHaveClass("w-full");
      expect(trigger.querySelector(".border-t")).toBeNull();
      expect(trigger.firstElementChild).toBe(screen.getByText("Worked"));
      expect(trigger.lastElementChild?.tagName.toLowerCase()).toBe("svg");

      trigger.focus();
      expect(document.activeElement).toBe(trigger);
      fireEvent.click(trigger);

      expect(trigger).toHaveAttribute("aria-expanded", "true");
      expect(trigger).toHaveAttribute("aria-controls");
      const pinLine = screen.getByTestId("turn-worked-fold-pin-line");
      expect(pinLine).toHaveAttribute("aria-hidden", "true");
      expect(pinLine).toHaveClass("top-2", "bottom-0", "left-1", "w-px", "bg-border");
      expect(pinLine.parentElement).toHaveClass("relative", "gap-1", "pt-2", "pl-4");
      expect(screen.getByText("Called 1 tool")).toBeDefined();

      fireEvent.click(trigger);
      expect(trigger).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByTestId("turn-worked-fold-pin-line")).toBeNull();
    });

    it("preserves an expanded Worked section when its duration updates", () => {
      const items: RenderItem[] = [
        tool(1),
        { kind: "text", itemId: "m1", text: "Done.", final: true },
      ];
      const view = (workedForS: number) => (
        <BlockRenderer items={items} sessionStatus="idle" workedForS={workedForS} />
      );
      const { rerender } = render(view(106));

      fireEvent.click(screen.getByRole("button", { name: "Worked for 1m 46s" }));
      expect(screen.getByText("Called 1 tool")).toBeDefined();

      rerender(view(107));
      expect(screen.getByRole("button", { name: "Worked for 1m 47s" })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      expect(screen.getByTestId("turn-worked-fold-pin-line")).toBeDefined();
      expect(screen.getByText("Called 1 tool")).toBeDefined();
    });

    function recordAnswerFades() {
      const previousAnimate = Object.getOwnPropertyDescriptor(Element.prototype, "animate");
      const fades: { node: Element; delay: number }[] = [];
      Object.defineProperty(Element.prototype, "animate", {
        configurable: true,
        value(this: Element, _frames: unknown, options: KeyframeAnimationOptions) {
          fades.push({ node: this, delay: options.delay ?? 0 });
          return { cancel: () => {} };
        },
      });
      onTestFinished(() => {
        if (previousAnimate) Object.defineProperty(Element.prototype, "animate", previousAnimate);
        else Reflect.deleteProperty(Element.prototype, "animate");
      });
      return fades;
    }

    it("reveals a new final answer below Worked, then its actions, without replaying it", () => {
      const fades = recordAnswerFades();
      const commentary: RenderItem = {
        kind: "text",
        itemId: "intro",
        final: true,
        phase: "commentary",
        text: "I'll check.",
      };
      const trace = [commentary, tool(1, "Bash")];
      const answer: RenderItem = {
        kind: "text",
        itemId: "answer",
        final: true,
        phase: "final_answer",
        text: "Summary with **emphasis**.\n\n- First\n- Second\n- Third",
      };
      const view = (items: RenderItem[], status: "running" | "idle") => (
        <div data-role="assistant">
          <div>
            <BlockRenderer items={items} sessionStatus={status} workedForS={9} />
          </div>
          <div data-assistant-actions="">
            <button type="button">Copy</button>
          </div>
        </div>
      );
      const { rerender, unmount } = render(view(trace, "running"));
      expect(screen.getByText("I'll check.")).toBeVisible();
      expect(fades).toHaveLength(0);
      rerender(view([...trace, answer], "running"));
      const heading = screen.getByRole("button", { name: "Worked for 9s" });
      expect(fades.map(({ node }) => node.tagName)).toEqual([
        "BUTTON",
        "P",
        "LI",
        "LI",
        "LI",
        "BUTTON",
      ]);
      expect(fades[0]!.node).toBe(heading);
      expect(fades[0]!.delay).toBe(0);
      expect(fades[1]!.delay).toBeGreaterThan(0);
      expect(fades[4]!.delay - fades[1]!.delay).toBeCloseTo(240);
      expect(fades[5]!.node).toBe(screen.getByRole("button", { name: "Copy" }));
      expect(fades[5]!.delay - fades[4]!.delay).toBeCloseTo(140);
      const paragraph = screen.getByText("emphasis").closest("p");
      rerender(view([...trace, answer], "idle"));
      expect(screen.getByText("emphasis").closest("p")).toBe(paragraph);
      expect(fades).toHaveLength(6);
      unmount();
      render(view([...trace, answer], "idle"));
      expect(fades).toHaveLength(6);
    });

    it("fades only new paragraphs when the final label arrives mid-stream", async () => {
      const fades = recordAnswerFades();
      const answer: Extract<RenderItem, { kind: "text" }> = {
        kind: "text",
        itemId: "answer",
        streamKey: "text#1",
        final: false,
        text: "First.",
      };
      const view = (text: typeof answer) => (
        <div data-role="assistant">
          <div>
            <BlockRenderer items={[tool(1), text]} sessionStatus="running" />
          </div>
          <div data-assistant-actions="">
            <button type="button">Copy</button>
          </div>
        </div>
      );
      const { rerender } = render(view(answer));
      const first = screen.getByText("First.");
      const marked = { ...answer, phase: "final_answer" } as const;
      rerender(view(marked));
      expect(screen.getByRole("button", { name: "Worked" })).toBeVisible();
      expect(fades.map(({ node }) => node.tagName)).toEqual(["BUTTON"]);
      rerender(view({ ...marked, text: "First.\n\nSecond." }));
      const second = await screen.findByText("Second.");
      await waitFor(() => expect(fades.map(({ node }) => node)).toContain(second));
      expect(fades.find(({ node }) => node === second)?.delay).toBe(0);
      expect(fades.some(({ node }) => node === first)).toBe(false);
      const actions = screen.getByText("Copy");
      expect(fades.some(({ node }) => node === actions)).toBe(false);
      rerender(view({ ...marked, text: "First.\n\nSecond.", final: true }));
      await waitFor(() => expect(fades.at(-1)?.node).toBe(actions));
    });

    it("shows the final answer immediately with reduced motion", () => {
      const fades = recordAnswerFades();
      const original = window.matchMedia.bind(window);
      const preference = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...original(query),
        matches: query === "(prefers-reduced-motion: reduce)",
      }));
      onTestFinished(() => preference.mockRestore());
      const trace = [tool(1)];
      const { rerender } = render(<BlockRenderer items={trace} sessionStatus="running" />);
      rerender(
        <BlockRenderer
          items={[
            ...trace,
            {
              kind: "text",
              itemId: "answer",
              final: true,
              phase: "final_answer",
              text: "Found it.",
            },
          ]}
          sessionStatus="idle"
        />,
      );
      expect(screen.getByRole("button", { name: "Worked" })).toBeVisible();
      expect(screen.getByText("Found it.")).toBeVisible();
      expect(fades).toHaveLength(0);
    });

    it("stages a newly completed unlabelled answer but keeps already streamed text visible", async () => {
      const calls = [tool(1, "Bash")];
      const answer: RenderItem = {
        kind: "text",
        itemId: "answer",
        final: true,
        text: "Found it.",
        streamKey: "text#1",
      };
      const view = (items: RenderItem[], status: "running" | "idle") => (
        <BlockRenderer items={items} sessionStatus={status} />
      );
      const { rerender, unmount } = render(view(calls, "running"));
      rerender(view([...calls, answer], "idle"));
      const section = screen.getByTestId("assistant-text-section");
      expect(section).toHaveAttribute("data-answer-waiting");
      await screen.findByRole("button", { name: "Worked" });
      expect(section).not.toHaveAttribute("data-answer-waiting");
      unmount();

      const streamed = render(view([...calls, { ...answer, final: false }], "running"));
      const paragraph = screen.getByText("Found it.");
      streamed.rerender(view([...calls, answer], "idle"));
      expect(screen.getByText("Found it.")).toBe(paragraph);
      expect(screen.getByTestId("assistant-text-section")).not.toHaveAttribute(
        "data-answer-waiting",
      );
    });

    it("folds Codex commentary into one row without the opt-in", () => {
      const items: RenderItem[] = [
        {
          kind: "text",
          itemId: "m0",
          text: "Reading the tests.",
          final: true,
          phase: "commentary",
        },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "Adding the case.", final: true, phase: "commentary" },
        tool(2, "Bash"),
        { kind: "text", itemId: "m2", text: "Added the test.", final: true, phase: "final_answer" },
      ];
      const view = render(<BlockRenderer items={items} sessionStatus="idle" workedForS={9} />);
      expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
      expect(screen.getByRole("button", { name: "Worked for 9s" })).toBeDefined();
      expect(screen.queryByText("Reading the tests.")).toBeNull();
      expect(screen.getByText("Added the test.")).toBeDefined();

      // A Codex bubble that ends without a marked answer keeps its last message.
      view.rerender(<BlockRenderer items={items.slice(0, 4)} sessionStatus="idle" />);
      expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(2);
      expect(screen.getByText("Adding the case.")).toBeDefined();
      expect(screen.queryByText("Reading the tests.")).toBeNull();
    });

    it("keeps tool output the answer points back to readable", () => {
      const report = "REPORT build 7f3a\ntests: 42 passed, 0 failed\nlint: clean\n";
      const items: RenderItem[] = [
        tool(1, "Bash", report),
        {
          kind: "text",
          itemId: "m1",
          text: "Done. The full report is printed above; scroll up to read it.",
          final: true,
        },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" workedForS={2} />
        </FileViewerContext.Provider>,
        { wrapper: TooltipProvider },
      );
      expect(screen.getByText(/printed above/)).toBeDefined();
      expect(screen.queryAllByText(/tests: 42 passed, 0 failed/)).not.toHaveLength(0);
    });

    it.each([undefined, "final_answer"] as const)(
      "keeps Codex commentary the answer points back to readable (answer phase %s)",
      (answerPhase) => {
        const summary = "Service summary: api healthy, worker healthy, scheduler degraded.";
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: summary, final: true, phase: "commentary" },
          tool(1, "Bash"),
          {
            kind: "text",
            itemId: "m1",
            text: "Done. The service summary is in my update above.",
            final: true,
            phase: answerPhase,
          },
        ];
        render(
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer items={items} sessionStatus="idle" workedForS={3} />
          </FileViewerContext.Provider>,
          { wrapper: TooltipProvider },
        );
        expect(screen.getByText(/in my update above/)).toBeDefined();
        expect(screen.queryAllByText(summary)).not.toHaveLength(0);
      },
    );

    it.each(["final_answer", undefined] as const)(
      "opens the run an answer points back to in place, with only its latest output (answer phase %s)",
      (answerPhase) => {
        const work: RenderItem[] = [
          {
            kind: "text",
            itemId: "m0",
            text: "Running the suite.",
            final: true,
            phase: "commentary",
          },
          tool(1, "Bash", "warming cache"),
          tool(2, "Bash", "tests: 42 passed, 0 failed"),
        ];
        const answer: RenderItem = {
          kind: "text",
          itemId: "m1",
          text: "The output is above.",
          final: true,
          phase: answerPhase,
        };
        const view = (items: RenderItem[], status: "running" | "idle") => (
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer items={items} sessionStatus={status} workedForS={3} />
          </FileViewerContext.Provider>
        );
        vi.useFakeTimers();
        try {
          const { rerender } = render(view(work, "running"), { wrapper: TooltipProvider });
          rerender(view([...work, answer], "idle"));
          // Without an answer phase the fold waits for the settle debounce.
          act(() => vi.advanceTimersByTime(1_000));
        } finally {
          vi.useRealTimers();
        }

        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        const worked = screen.getByRole("button", { name: "Worked for 3s" });
        expect(worked).toHaveAttribute("aria-expanded", "true");
        expect(screen.getAllByText("Running the suite.")).toHaveLength(1);
        expect(screen.getByRole("button", { name: "Ran 2 shell commands" })).toHaveAttribute(
          "aria-expanded",
          "true",
        );
        expect(screen.getAllByText(/tests: 42 passed/)).toHaveLength(1);
        expect(screen.queryByText(/warming cache/)).toBeNull();

        fireEvent.click(worked);
        expect(worked).toHaveAttribute("aria-expanded", "false");
        expect(screen.queryByText(/tests: 42 passed/)).toBeNull();
        expect(screen.getByText("The output is above.")).toBeDefined();
      },
    );

    it.each([
      ["opened the fold", ["Worked for 3s"], true],
      ["opened the fold and its run", ["Worked for 3s", "Ran 2 shell commands"], true],
      [
        "closed the run again",
        ["Worked for 3s", "Ran 2 shell commands", "Ran 2 shell commands"],
        false,
      ],
    ])(
      "shows the latest output only if the reader left it open when the answer settles: %s",
      (_opened, headings, opens) => {
        const work = [tool(1, "Bash", "warming cache"), tool(2, "Bash", "tests: 42 passed")];
        const view = (final: boolean) => (
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer
              items={[...work, { kind: "text", itemId: "m1", text: "The output is above.", final }]}
              sessionStatus="idle"
              workedForS={3}
            />
          </FileViewerContext.Provider>
        );
        const { rerender } = render(view(false), { wrapper: TooltipProvider });
        for (const name of headings) fireEvent.click(screen.getByRole("button", { name }));
        expect(screen.queryByText(/tests: 42 passed/)).toBeNull();

        rerender(view(true));
        expect(screen.getByRole("button", { name: "Ran 2 shell commands" })).toHaveAttribute(
          "aria-expanded",
          String(opens),
        );
        expect(screen.queryAllByText(/tests: 42 passed/)).toHaveLength(opens ? 1 : 0);
        expect(screen.queryByText(/warming cache/)).toBeNull();
      },
    );

    it("opens the shell run an answer points back to past a dispatch card", () => {
      const items: RenderItem[] = [
        tool(1, "Bash", "tests: 42 passed"),
        tool(2, "sys_session_send", "sent"),
        { kind: "text", itemId: "m1", text: "The output is above.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" workedForS={2} />
        </FileViewerContext.Provider>,
        { wrapper: TooltipProvider },
      );
      expect(screen.getByRole("button", { name: "Ran 1 shell command" })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      expect(screen.getAllByText(/tests: 42 passed/)).toHaveLength(1);
    });

    it("keeps the run folded when the answer only compares with above", () => {
      const items: RenderItem[] = [
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "CPU stayed above 90% during the run.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" workedForS={2} />
        </FileViewerContext.Provider>,
        { wrapper: TooltipProvider },
      );
      expect(screen.getByRole("button", { name: "Worked for 2s" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.queryByText(/Ran 1 shell command/)).toBeNull();
    });

    describe("with foldNarration", () => {
      it("folds narration and work behind one row, leaving the last message", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "I'll write the placeholder first.", final: true },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Encrypting it now.", final: true },
          tool(2, "Bash"),
          { kind: "reasoning", itemId: "r0", text: "Checking the output.", duration: 2 },
          { kind: "text", itemId: "m2", text: "Lorem ipsum dolor sit amet.", final: true },
          { kind: "reasoning", itemId: "r1", text: "Wrapping up.", duration: 1 },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" workedForS={24} foldNarration />);

        const fold = screen.getByRole("button", { name: "Worked for 24s" });
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        const answer = screen.getByText("Lorem ipsum dolor sit amet.");
        expect(
          fold.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
        expect(screen.queryByText("I'll write the placeholder first.")).toBeNull();
        expect(screen.queryByText("Encrypting it now.")).toBeNull();

        fireEvent.click(fold);
        const first = screen.getByText("I'll write the placeholder first.");
        const second = screen.getByText("Encrypting it now.");
        expect(
          first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
        expect(
          second.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
      });

      it("folds progress messages in a turn without tool calls", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "I'll show a few progress updates.", final: true },
          { kind: "text", itemId: "m1", text: "Read the message.", final: true },
          { kind: "text", itemId: "m2", text: "Final placeholder answer.", final: true },
        ];
        const view = render(<BlockRenderer items={items} sessionStatus="idle" />);
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getByText("Read the message.")).toBeDefined();

        view.rerender(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        return waitFor(() => {
          expect(screen.getByRole("button", { name: "Worked" })).toBeDefined();
          expect(screen.queryByText("Read the message.")).toBeNull();
          expect(screen.getByText("Final placeholder answer.")).toBeDefined();
        });
      });

      it("merges trailing reasoning into the same fold in a turn without tool calls", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Gathering context.", final: true },
          { kind: "text", itemId: "m1", text: "Final placeholder answer.", final: true },
          { kind: "reasoning", itemId: "r0", text: "Wrapping up.", duration: 1 },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        const fold = screen.getByRole("button", { name: "Worked" });
        const answer = screen.getByText("Final placeholder answer.");
        expect(
          fold.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
        expect(screen.queryByText("Gathering context.")).toBeNull();
      });

      it("folds only Codex commentary when the turn reports answer phases", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Plan: multiply, then save.", final: true },
          {
            kind: "text",
            itemId: "m1",
            text: "Multiplying first.",
            final: true,
            phase: "commentary",
          },
          tool(1, "Bash"),
          {
            kind: "text",
            itemId: "m2",
            text: "17 × 23 = 391.",
            final: true,
            phase: "partial_answer",
          },
          tool(2, "Bash"),
          { kind: "text", itemId: "m3", text: "Done.", final: true, phase: "final_answer" },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        expect(screen.queryByText("Multiplying first.")).toBeNull();
        // Answer text and an unlabelled message stay visible beside the folds.
        expect(screen.getByText("17 × 23 = 391.")).toBeDefined();
        expect(screen.getByText("Done.")).toBeDefined();
        expect(screen.getByText("Plan: multiply, then save.")).toBeDefined();
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(2);
      });

      it("folds commentary that follows the final answer", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "It is 391.", final: true, phase: "final_answer" },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Saved it.", final: true, phase: "commentary" },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        expect(screen.getByText("It is 391.")).toBeDefined();
        expect(screen.queryByText("Saved it.")).toBeNull();
      });

      it("falls back to the last message when no answer phase is reported", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Checking.", final: true, phase: "commentary" },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Still checking.", final: true, phase: "commentary" },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        expect(screen.queryByText("Checking.")).toBeNull();
        expect(screen.getByText("Still checking.")).toBeDefined();
      });

      it("leaves a single-message turn and a live turn unfolded until it settles", () => {
        const answerOnly: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Just the answer.", final: true },
        ];
        const view = render(
          <BlockRenderer items={answerOnly} sessionStatus="idle" foldNarration />,
        );
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();

        const live: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Starting.", final: true },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Still going.", final: true },
        ];
        view.rerender(
          <BlockRenderer
            items={live}
            sessionStatus="running"
            turnLifecycle="streaming"
            foldNarration
          />,
        );
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getByText("Starting.")).toBeDefined();

        view.rerender(
          <BlockRenderer
            items={live}
            sessionStatus="idle"
            turnLifecycle="completed"
            foldNarration
          />,
        );
        return waitFor(() => {
          expect(screen.getByRole("button", { name: "Worked" })).toBeDefined();
          expect(screen.queryByText("Starting.")).toBeNull();
          expect(screen.getByText("Still going.")).toBeDefined();
        });
      });

      it("keeps a terminal error turn and pending approvals visible", () => {
        const failed: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Trying the build.", final: true },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Build output looked odd.", final: true },
          { kind: "error", itemId: null, source: "", code: "server_error", message: "Failed." },
        ];
        const view = render(<BlockRenderer items={failed} sessionStatus="idle" foldNarration />);
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getByText("Trying the build.")).toBeDefined();
        view.unmount();

        const parked: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Need approval.", final: true },
          tool(1, "Bash"),
          elicitation("pending", null),
          { kind: "text", itemId: "m1", text: "Waiting on you.", final: true },
        ];
        const parkedView = render(
          <BlockRenderer items={parked} sessionStatus="idle" foldNarration />,
        );
        expect(screen.getByRole("button", { name: "Worked" })).toBeDefined();
        expect(screen.queryByText("Need approval.")).toBeNull();
        expect(screen.getByText("Waiting on you.")).toBeDefined();
        expect(screen.getByText("Claude wants to call Bash", { exact: false })).toBeDefined();

        // A fold that has shown stays latched, so mount the parked turn fresh.
        parkedView.unmount();
        render(
          <BlockRenderer
            items={parked}
            sessionStatus="idle"
            isLastAssistant
            hasPendingElicitation
            foldNarration
          />,
        );
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getByText("Need approval.")).toBeDefined();
      });

      it("keeps narration visible in a turn that failed or hit a denial", () => {
        const denied: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Trying the deploy.", final: true },
          tool(1, "Bash"),
          { kind: "policy_denied", itemId: null, reason: "Blocked.", phase: "request" },
          { kind: "text", itemId: "m1", text: "Deploy was blocked.", final: true },
        ];
        const view = render(<BlockRenderer items={denied} sessionStatus="idle" foldNarration />);
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        expect(screen.getByText("Trying the deploy.")).toBeDefined();
        expect(screen.getByText("Deploy was blocked.")).toBeDefined();

        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Starting the build.", final: true },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Partial output.", final: true },
        ];
        for (const turnLifecycle of ["failed", "cancelled", "incomplete"] as const) {
          view.rerender(
            <BlockRenderer
              items={items}
              sessionStatus="idle"
              turnLifecycle={turnLifecycle}
              foldNarration
            />,
          );
          expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
          expect(screen.getByText("Starting the build.")).toBeDefined();
        }
      });

      it("still folds narration after a retry that succeeded", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Calling the model.", final: true },
          { kind: "retry", itemId: null, source: "", attempt: 1, maxAttempts: 3, delaySeconds: 1 },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "All done.", final: true },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        expect(screen.queryByText("Calling the model.")).toBeNull();
        expect(screen.getByText("All done.")).toBeDefined();
      });

      // The rule is decided per bubble, so a commentary-only bubble falls back too.
      it.each([undefined, "commentary" as const])(
        "keeps a continued bubble's last message visible (phase: %s)",
        (phase) => {
          // A later bubble may answer a wake or a question card, not this turn.
          const items: RenderItem[] = [
            { kind: "text", itemId: "m0", text: "Dispatching sub-agents.", final: true, phase },
            tool(1, "Agent"),
            { kind: "text", itemId: "m1", text: "Here is the answer.", final: true, phase },
          ];
          const inputs = { items, sessionStatus: "idle" as const, continued: true };
          expect(rendersOnlyWorkedFold({ ...inputs, foldNarration: true })).toBe(false);
          render(<BlockRenderer {...inputs} foldNarration />);
          expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
          expect(screen.getByText("Here is the answer.")).toBeDefined();
          expect(screen.queryByText("Dispatching sub-agents.")).toBeNull();

          const textOnly = { ...inputs, items: [items[0]!, items[2]!] };
          expect(rendersOnlyWorkedFold({ ...textOnly, foldNarration: true })).toBe(false);
        },
      );

      it("keeps the last non-blank message as the answer", () => {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Looking into it.", final: true },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "The real answer.", final: true },
          { kind: "text", itemId: "m2", text: "  \n", final: true },
        ];
        render(<BlockRenderer items={items} sessionStatus="idle" foldNarration />);
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        expect(screen.getByText("The real answer.")).toBeDefined();
        expect(screen.queryByText("Looking into it.")).toBeNull();
      });
    });

    describe("expanding traces in place", () => {
      const settledItems = (): RenderItem[] => [
        tool(1),
        { kind: "text", itemId: "m1", text: "Done.", final: true },
      ];

      it("pauses follow on manual expansion at every level and keeps the clicked heading in place", () => {
        const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
        onTestFinished(() => scroll.mockRestore());
        const pauseFollow = vi.fn();
        render(
          <TraceExpansionContext.Provider value={pauseFollow}>
            <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
              <BlockRenderer items={settledItems()} sessionStatus="idle" />
            </FileViewerContext.Provider>
          </TraceExpansionContext.Provider>,
        );
        for (const [i, name] of ["Worked", "Called 1 tool", "Tool 1"].entries()) {
          const trigger = screen.getByRole("button", { name, expanded: false });
          fireEvent.click(trigger);
          expect(trigger).toHaveAttribute("aria-expanded", "true");
          expect(pauseFollow).toHaveBeenCalledTimes(i + 1);
        }
        fireEvent.click(screen.getByRole("button", { name: "Tool 1", expanded: true }));
        expect(pauseFollow).toHaveBeenCalledTimes(3);
        expect(scroll).not.toHaveBeenCalled();
      });

      it("holds native scroll anchoring through overlapping expansions", () => {
        vi.useFakeTimers();
        try {
          render(
            <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
              <div style={{ overflowY: "auto" }} data-testid="scroller">
                <BlockRenderer items={settledItems()} sessionStatus="idle" />
              </div>
            </FileViewerContext.Provider>,
          );
          const scroller = screen.getByTestId("scroller");
          fireEvent.click(screen.getByText("Worked"));
          expect(scroller).toHaveAttribute("data-expanding-trace");
          act(() => vi.advanceTimersByTime(250));
          fireEvent.click(screen.getByRole("button", { name: "Called 1 tool" }));
          act(() => vi.advanceTimersByTime(200));
          expect(scroller).toHaveAttribute("data-expanding-trace");
          act(() => vi.advanceTimersByTime(200));
          expect(scroller).not.toHaveAttribute("data-expanding-trace");
        } finally {
          vi.useRealTimers();
        }
      });

      it("never scrolls on the animateCollapse mount-close cycle", async () => {
        const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
        onTestFinished(() => scroll.mockRestore());
        const { rerender } = render(
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer items={settledItems()} sessionStatus="idle" turnLifecycle="streaming" />
          </FileViewerContext.Provider>,
        );
        rerender(
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer items={settledItems()} sessionStatus="idle" turnLifecycle="completed" />
          </FileViewerContext.Provider>,
        );
        await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());
        await waitFor(() => expect(screen.queryByText("Called 1 tool")).toBeNull());
        expect(scroll).not.toHaveBeenCalled();
      });
    });

    it("trusts turnLifecycle over sessionStatus for liveness", async () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Looking around.", final: true },
        tool(1),
        { kind: "text", itemId: "m1", text: "Answer text.", final: false },
      ];
      // Streaming turn: stays expanded even though the session status
      // lags (e.g. a stale snapshot said idle).
      const { rerender } = render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" turnLifecycle="streaming" />
        </FileViewerContext.Provider>,
      );
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Looking around.")).toBeDefined();

      // Completed turn folds even while the SESSION is still running
      // (a later turn is the live one, not this bubble) — after the
      // settle debounce.
      rerender(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="running" turnLifecycle="completed" />
        </FileViewerContext.Provider>,
      );
      await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());
      // The trace collapses a frame later (it mounts open to animate away).
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
          "aria-expanded",
          "false",
        ),
      );
      expect(screen.getByText("Looking around.")).toBeDefined();
      expect(screen.getByText("Answer text.")).toBeDefined();
    });

    it("keeps persistent dispatch cards visible outside the fold", () => {
      const dispatch: RenderItem = {
        kind: "tool",
        itemId: "fc_send",
        execution: {
          name: "sys_session_send",
          arguments: { agent: "deep_thought", title: "q1" },
          argsSummary: "",
          callId: "c_send",
          agentName: "nessie",
          executedBy: "server",
          output: "ok",
        },
        output: "ok",
        state: "output-available",
        startedAt: null,
        duration: undefined,
      };
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Dispatching.", final: true },
        dispatch,
        tool(1),
        { kind: "text", itemId: "m1", text: "Relayed.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      // The dispatch card and both assistant messages stay visible.
      expect(screen.getByText("Start child session:")).toBeDefined();
      expect(screen.getByText("Dispatching.")).toBeDefined();
      expect(screen.queryByText("Tool 1")).toBeNull();
      expect(screen.getByText("Relayed.")).toBeDefined();
    });

    const messageToWorker = (output: string | null, state: ToolState): RenderItem => ({
      kind: "tool",
      itemId: "fc_message",
      execution: {
        name: "mcp__omnigent__sys_session_message",
        arguments: { session_id: "s_worker", message: "Reproduce the bug.\n\nList the carts." },
        argsSummary: "",
        callId: "c_message",
        agentName: "nessie",
        executedBy: "server",
        output,
      },
      output,
      state,
      startedAt: null,
      duration: undefined,
    });

    function renderWithWorker(items: RenderItem[], sessionStatus: "idle" | "running" = "idle") {
      const client = new QueryClient();
      client.setQueryData(["session", "s_worker"], {
        title: "Repro worker",
        parentSessionId: null,
      });
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
              <BlockRenderer items={items} sessionStatus={sessionStatus} />
            </FileViewerContext.Provider>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    }

    it("shows an accepted message to another session once, as a To… row outside the fold", () => {
      renderWithWorker([
        { kind: "text", itemId: "m0", text: "Briefing the worker.", final: true },
        messageToWorker('{"queued": true, "item_id": "i_1"}', "output-available"),
        tool(1),
        { kind: "text", itemId: "m1", text: "Briefed.", final: true },
      ]);
      expect(screen.getByTestId("outbound-session-message")).toHaveAttribute("data-status", "sent");
      expect(screen.getByTestId("message-destination").textContent).toBe("To@Repro worker");
      expect(screen.getByRole("link", { name: "@Repro worker" })).toHaveAttribute(
        "href",
        "/c/s_worker",
      );
      expect(screen.getByTestId("expand-sent-message").textContent).toBe("Reproduce the bug.");
      expect(screen.queryByText("List the carts.")).toBeNull();

      // The fold holds only the other tool: the message is not also a tool row in there.
      fireEvent.click(screen.getByRole("button", { name: "Worked" }));
      expect(screen.getByText("Called 1 tool")).toBeDefined();
      expect(screen.queryByText(/Session message/)).toBeNull();
      expect(screen.getAllByTestId("outbound-session-message")).toHaveLength(1);

      fireEvent.click(screen.getByTestId("expand-sent-message"));
      expect(screen.getByText("List the carts.")).toBeDefined();
      fireEvent.click(screen.getByTestId("collapse-sent-message"));
      expect(screen.queryByText("List the carts.")).toBeNull();
    });

    it.each([
      {
        status: "sending",
        output: null,
        state: "input-available",
        label: "Sending to@Repro worker",
        note: "",
        detail: null,
      },
      {
        status: "not_sent",
        output: '{"error": "Session message refused", "delivery": "refused"}',
        state: "output-available",
        label: "Not sent to@Repro worker",
        note: "· Session message refused",
        detail: "Session message refused",
      },
      {
        status: "unconfirmed",
        output: '{"error": "Delivery could not be confirmed", "delivery": "unconfirmed"}',
        state: "output-available",
        label: "Could not confirm send to@Repro worker",
        note: "· don't resend automatically",
        detail: "Delivery could not be confirmed",
      },
    ] as const)(
      "labels a $status send without a message surface, expandable to its text",
      ({ status, output, state, label, note, detail }) => {
        renderWithWorker([messageToWorker(output, state)], "running");
        const row = screen.getByTestId("outbound-session-message");
        expect(row).toHaveAttribute("data-status", status);
        expect(row).not.toHaveClass("ring-1");
        expect(screen.getByTestId("message-destination").textContent).toBe(label);
        const toggle = screen.getByTestId("toggle-unsent-message");
        expect(toggle.textContent).toBe(note);
        expect(screen.queryByText("List the carts.")).toBeNull();

        fireEvent.click(toggle);
        expect(toggle).toHaveAttribute("aria-expanded", "true");
        expect(screen.getByText("List the carts.")).toBeDefined();
        if (detail !== null) expect(screen.getByText(detail, { selector: "p" })).toBeDefined();
      },
    );

    const slashReceipt = (name = "dev-productivity:simplify"): RenderItem => ({
      kind: "slash_command",
      itemId: "sc_turn",
      slashKind: "skill",
      name,
      arguments: "",
      output: null,
    });

    it("keeps a slash-command receipt visible after the turn settles", () => {
      // A skill invocation's receipt is a durable record of what the
      // user ran. When the agent's reply lands in the same bubble it
      // must stay visible, not fold behind the Worked row with it.
      const items: RenderItem[] = [
        slashReceipt(),
        { kind: "text", itemId: "m1", text: "Acknowledged.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Skill")).toBeDefined();
      expect(screen.getByText("dev-productivity:simplify")).toBeDefined();
      expect(screen.getByText("Acknowledged.")).toBeDefined();
    });

    it("keeps a slash-command receipt visible outside a folded work run", () => {
      const items: RenderItem[] = [
        slashReceipt(),
        tool(1),
        tool(2),
        { kind: "text", itemId: "m1", text: "Acknowledged.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      // The tool run folds, but the receipt and the answer stay visible.
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByText("Skill")).toBeDefined();
      expect(screen.getByText("dev-productivity:simplify")).toBeDefined();
      expect(screen.queryByText("Tool 1")).toBeNull();
      expect(screen.getByText("Acknowledged.")).toBeDefined();
    });

    const elicitation = (
      status: "pending" | "responded",
      response: { action: "accept" } | null,
    ): RenderItem => ({
      kind: "elicitation",
      itemId: "el_1",
      elicitationId: "elc_1",
      message: "Claude wants to call Bash",
      phase: "pre_tool",
      policyName: "claude_native_permission",
      contentPreview: "",
      requestedSchema: {},
      status,
      response,
    });

    it("folds resolved approval cards inside the trace", () => {
      // A responded approval is part of the work's history — it folds
      // in document order with the rest of the trace instead of
      // dangling between the Worked row and the answer.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Requesting approval.", final: true },
        elicitation("responded", { action: "accept" }),
        tool(1),
        { kind: "text", itemId: "m1", text: "All done.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.queryByTestId("approval-card")).toBeNull();
      expect(screen.getByText("All done.")).toBeDefined();

      fireEvent.click(screen.getByText("Worked"));
      const card = screen.getByTestId("approval-card");
      expect(card.getAttribute("data-state")).toBe("responded");
      expect(screen.getByText("Requesting approval.")).toBeDefined();
    });

    it("keeps a pending elicitation visible outside the fold", () => {
      // Defensive: ChatPage normally floats pending cards to the page
      // bottom, but if one reaches the renderer it must never be
      // hidden behind a click — it is actionable.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Requesting approval.", final: true },
        elicitation("pending", null),
        tool(1),
        { kind: "text", itemId: "m1", text: "All done.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByTestId("approval-card").getAttribute("data-state")).toBe("pending");
      expect(screen.getByText("Requesting approval.")).toBeDefined();
    });

    it("keeps an earlier assistant message visible when the turn ends on tools", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Starting work.", final: true },
        tool(1),
        tool(2),
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByText("Starting work.")).toBeDefined();
      expect(screen.queryByText("Called 2 tools")).toBeNull();
    });

    it("folds trailing bookkeeping tools (turn_diff) instead of blocking the fold", () => {
      // codex-native appends a `turn_diff` mirror AFTER the final
      // message; the answer detection must look past it so codex
      // turns still demarcate, and the diff folds as process.
      const turnDiff: RenderItem = {
        kind: "tool",
        itemId: "fc_diff",
        execution: {
          name: "turn_diff",
          arguments: {},
          argsSummary: "",
          callId: "c_diff",
          agentName: "codex",
          executedBy: "server",
          output: "diff",
        },
        output: "diff",
        state: "output-available",
        startedAt: null,
        duration: undefined,
      };
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Editing the file.", final: true },
        tool(1, "shell"),
        { kind: "text", itemId: "m1", text: "Edit landed.", final: true },
        turnDiff,
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByText("Edit landed.")).toBeDefined();
      expect(screen.getByText("Editing the file.")).toBeDefined();
      expect(screen.queryByText("Turn diff")).toBeNull();

      // Expanding the Worked row reveals the trace; the diff sits in
      // the (still-collapsed) tool-run group alongside the shell call.
      fireEvent.click(screen.getByText("Worked"));
      expect(screen.getByText("Editing the file.")).toBeDefined();
      const runLabel = screen.getByText("Ran 1 shell command, called 1 other tool");
      fireEvent.click(runLabel);
      expect(screen.getByText("Turn diff")).toBeDefined();
    });

    it("keeps narration visible when a continued turn yields to sub-agents", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Dispatching two sub-agents.", final: true },
        tool(1, "Agent"),
        tool(2, "Agent"),
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" continued workedForS={42} />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByText("Worked for 42s")).toBeDefined();
      expect(screen.getByText("Dispatching two sub-agents.")).toBeDefined();
      expect(screen.queryByText("Called 2 tools")).toBeNull();

      fireEvent.click(screen.getByText("Worked for 42s"));
      expect(screen.getByText("Dispatching two sub-agents.")).toBeDefined();
      expect(screen.getByText("Called 2 tools")).toBeDefined();
    });

    describe("task markers", () => {
      const marker = (
        entryId: string,
        status: string,
        name: string,
        turnElapsedS?: number,
        native = false,
      ): RenderItem => ({
        kind: "subagent_activity",
        itemId: `item_${entryId}`,
        data: {
          type: "resource_event",
          event_type: "session.journal.task",
          resource_type: "journal",
          resource_id: "hello",
          resource: { name, status, text: null, entry_id: native ? null : entryId, native },
        },
        ...(turnElapsedS !== undefined ? { turnElapsedS } : {}),
      });
      const planLine = (entryId: string, added: string, turnElapsedS: number): RenderItem => ({
        kind: "subagent_activity",
        itemId: `item_${entryId}`,
        data: {
          type: "resource_event",
          event_type: "session.journal.plan",
          resource_type: "journal",
          resource_id: entryId,
          resource: {
            change: "updated",
            name: "Stage checks",
            tasks: 32,
            added: [added],
            removed: [],
            entry_id: entryId,
          },
        },
        turnElapsedS,
      });
      const text = (itemId: string, value: string, phase?: "commentary" | "final_answer") =>
        ({
          kind: "text",
          itemId,
          text: value,
          final: true,
          ...(phase ? { phase } : {}),
        }) satisfies RenderItem;
      const turn = (
        items: RenderItem[],
        props: Partial<Parameters<typeof BlockRenderer>[0]> = {},
        workflows = true,
      ) => (
        <MemoryRouter>
          <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { workflows } }}>
            <BlockRenderer items={items} sessionStatus="idle" {...props} />
          </CapabilitiesProvider>
        </MemoryRouter>
      );
      // What a settled turn shows before anything is expanded, in order.
      const outline = () =>
        Array.from(
          document.querySelectorAll(
            '.turn-fold-row button, [data-testid="task-activity"], [data-testid="assistant-text-section"]',
          ),
          (node) => node.textContent?.trim(),
        );

      it("folds the work between a Codex turn's task markers, timing each fold by its markers", () => {
        render(
          turn(
            [
              text("m0", "I'll check what the coordinator reviews.", "commentary"),
              tool(1, "Bash"),
              tool(2, "Bash"),
              text("m1", "I'm tracking this follow-up in the journal.", "commentary"),
              planLine("p1", "Explain the stage", 36),
              marker("e1", "started", "Explain the stage", 37),
              tool(3, "Bash"),
              tool(4, "Bash"),
              text("m2", "The coordinator checked the ticket 29 times.", "commentary"),
              tool(5, "Bash"),
              marker("e2", "done", "Explain the stage", 142),
              text("m3", "Because it checked progress, not the stage.", "final_answer"),
            ],
            { workedForS: 150 },
          ),
        );
        expect(outline()).toEqual([
          "Worked for 36s",
          "Updated the plan: added Explain the stage",
          "Started Explain the stage",
          "Worked for 1m 45s",
          "Completed Explain the stage",
          "Because it checked progress, not the stage.",
        ]);

        fireEvent.click(screen.getByRole("button", { name: "Worked for 1m 45s" }));
        expect(screen.getByText("The coordinator checked the ticket 29 times.")).toBeDefined();
        expect(screen.getByText("Ran 2 shell commands")).toBeDefined();
        expect(screen.getByText("Ran 1 shell command")).toBeDefined();
        expect(screen.queryByText("I'll check what the coordinator reviews.")).toBeNull();
      });

      it("keeps Claude Code's narration between the folds a task's markers bound", () => {
        render(
          turn(
            [
              text("m0", "I'll check what the coordinator reviews."),
              tool(1, "Bash"),
              text("m1", "I'm tracking this follow-up in the journal."),
              marker("e1", "started", "Explain the stage", 20),
              tool(2, "Bash"),
              text("m2", "The coordinator checked the ticket 29 times."),
              tool(3, "Bash"),
              marker("e2", "done", "Explain the stage", 90),
              text("m3", "Because it checked progress, not the stage."),
            ],
            { workedForS: 100 },
          ),
        );
        // A stretch with more than one work run can't time each run, like a turn without markers.
        expect(outline()).toEqual([
          "I'll check what the coordinator reviews.",
          "Worked for 20s",
          "I'm tracking this follow-up in the journal.",
          "Started Explain the stage",
          "Worked",
          "The coordinator checked the ticket 29 times.",
          "Worked",
          "Completed Explain the stage",
          "Because it checked progress, not the stage.",
        ]);
      });

      it("folds the tool calls on either side of a marker separately", () => {
        render(
          turn(
            [
              tool(1, "Agent"),
              marker("e1", "started", "Say hello", 4),
              tool(2, "Agent"),
              marker("e2", "done", "Say hello", 7),
              text("m1", "Said hello."),
            ],
            { workedForS: 9 },
          ),
        );
        expect(outline()).toEqual([
          "Worked for 4s",
          "Started Say hello",
          "Worked for 3s",
          "Completed Say hello",
          "Said hello.",
        ]);
        fireEvent.click(screen.getByRole("button", { name: "Worked for 4s" }));
        fireEvent.click(screen.getByRole("button", { name: "Worked for 3s" }));
        expect(screen.getAllByText("Called 1 tool")).toHaveLength(2);
      });

      it("reads Worked on both sides of a marker whose place in the turn is unknown", () => {
        render(
          turn(
            [tool(1), marker("e1", "started", "Say hello"), tool(2), text("m1", "Said hello.")],
            {
              workedForS: 9,
            },
          ),
        );
        expect(outline()).toEqual(["Worked", "Started Say hello", "Worked", "Said hello."]);
      });

      it("leaves a turn with markers but no message unfolded unless it continues", () => {
        const items = [tool(1), marker("e1", "started", "Say hello", 4), tool(2)];
        const view = render(turn(items, { workedForS: 10 }));
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getAllByText("Called 1 tool")).toHaveLength(2);
        view.unmount();

        render(turn(items, { workedForS: 10, continued: true }));
        expect(outline()).toEqual(["Worked for 4s", "Started Say hello", "Worked for 6s"]);
      });

      it("keeps a failure and a pending approval in view around markers", () => {
        const failed: RenderItem[] = [
          tool(1, "Bash"),
          marker("e1", "started", "Say hello", 4),
          tool(2, "Bash"),
          { kind: "error", itemId: null, source: "", code: "server_error", message: "Failed." },
        ];
        const view = render(turn(failed, { workedForS: 9 }));
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getAllByText("Ran 1 shell command")).toHaveLength(2);
        view.unmount();

        render(
          turn([
            tool(1, "Bash"),
            marker("e1", "started", "Say hello", 4),
            elicitation("pending", null),
            tool(2, "Bash"),
            text("m1", "Waiting on you."),
          ]),
        );
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(2);
        expect(screen.getByTestId("approval-card").getAttribute("data-state")).toBe("pending");
        expect(screen.getByTestId("task-activity").textContent).toBe("Started Say hello");
      });

      it("doesn't split a fold at a marker the chat hides", () => {
        const items = (native: boolean) => [
          tool(1),
          marker("e1", "started", "Say hello", 4, native),
          tool(2),
          text("m1", "Said hello."),
        ];
        // Without workflows, a plan task's marker renders nothing, so its work folds as one.
        const view = render(turn(items(false), { workedForS: 9 }, false));
        expect(outline()).toEqual(["Worked for 9s", "Said hello."]);
        view.unmount();

        // The agent's own tasks show either way.
        render(turn(items(true), { workedForS: 9 }, false));
        expect(outline()).toEqual([
          "Worked for 4s",
          "Started Say hello",
          "Worked for 5s",
          "Said hello.",
        ]);
      });

      it("folds a marker turn once it settles, keeping its markers mounted", async () => {
        const items: RenderItem[] = [
          tool(1, "Bash"),
          marker("e1", "started", "Say hello", 4),
          tool(2, "Bash"),
          marker("e2", "done", "Say hello", 7),
          text("m1", "Said hello."),
        ];
        const view = render(
          turn(items, { sessionStatus: "running", turnLifecycle: "streaming", workedForS: 9 }),
        );
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        const [started, done] = screen.getAllByTestId("task-activity");

        view.rerender(
          turn(items, { sessionStatus: "running", turnLifecycle: "completed", workedForS: 9 }),
        );
        // The fold waits out the settle debounce, then folds both runs.
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        await waitFor(() => expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(2));
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Worked for 3s" })).toHaveAttribute(
            "aria-expanded",
            "false",
          ),
        );
        const [startedAfter, doneAfter] = screen.getAllByTestId("task-activity");
        expect(startedAfter).toBe(started);
        expect(doneAfter).toBe(done);
      });

      it("keeps a sub-agent's notice between the markers it landed between", () => {
        const returned: RenderItem = {
          kind: "subagent_activity",
          itemId: "notice_returned",
          data: {
            type: "resource_event",
            event_type: "session.subagent.returned",
            resource_type: "session",
            resource_id: "conv_child",
            resource: { title: "Peirce" },
          },
        };
        const follows = (earlier: Node, later: Node) =>
          (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
        // No work between the markers: the notice stays in view instead of joining
        // the fold before "Started".
        const view = render(
          turn(
            [
              tool(1, "Agent"),
              marker("e1", "started", "Say hello", 4),
              returned,
              marker("e2", "done", "Say hello", 7),
              text("m1", "Said hello."),
            ],
            { workedForS: 9 },
          ),
        );
        const [started, done] = screen.getAllByTestId("task-activity");
        const notice = screen.getByTestId("subagent-activity");
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
        expect(follows(started!, notice) && follows(notice, done!)).toBe(true);
        view.unmount();

        // Nor does it join the work after a marker when none came before it.
        render(
          turn(
            [
              text("m0", "Checking in with Peirce."),
              returned,
              marker("e1", "started", "Say hello", 4),
              tool(1, "Agent"),
              text("m1", "Said hello."),
            ],
            { workedForS: 9 },
          ),
        );
        expect(
          follows(screen.getByTestId("subagent-activity"), screen.getByTestId("task-activity")),
        ).toBe(true);
        expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
      });
    });

    describe("sub-agent notices", () => {
      const notice = (itemId: string, phase: "delegated" | "returned"): RenderItem => ({
        kind: "subagent_activity",
        itemId,
        data: {
          type: "resource_event",
          event_type: `session.subagent.${phase}`,
          resource_type: "session",
          resource_id: "conv_child",
          resource: { title: "Peirce" },
        },
      });
      const text = (itemId: string, value: string): RenderItem => ({
        kind: "text",
        itemId,
        text: value,
        final: true,
      });
      const renderTurn = (items: RenderItem[], continued = false) =>
        render(
          <MemoryRouter>
            <BlockRenderer items={items} sessionStatus="idle" continued={continued} />
          </MemoryRouter>,
        );
      const noticeLabels = () =>
        screen.queryAllByTestId("subagent-activity").map((node) => node.textContent);

      it("folds mid-turn notices into the work around them", () => {
        renderTurn([
          tool(1, "spawn_agent"),
          notice("n1", "delegated"),
          tool(2, "wait"),
          notice("n2", "returned"),
          text("m1", "Peirce finished the recording."),
        ]);
        expect(screen.getByText("Peirce finished the recording.")).toBeDefined();
        expect(noticeLabels()).toEqual([]);

        fireEvent.click(screen.getByRole("button", { name: "Worked" }));
        expect(noticeLabels()).toEqual(["Started Peirce", "Completed Peirce"]);
      });

      it.each([false, true])(
        "shows trailing notices only until the turn continues (continued = %s)",
        (continued) => {
          renderTurn(
            [text("m1", "Starting Peirce."), tool(1, "spawn_agent"), notice("n1", "delegated")],
            continued,
          );
          expect(screen.getAllByRole("button", { name: "Worked" })).toHaveLength(1);
          expect(noticeLabels()).toEqual(continued ? [] : ["Started Peirce"]);
        },
      );

      it.each([
        {
          shape: "between two messages",
          continued: false,
          items: [
            tool(1, "spawn_agent"),
            text("m1", "Peirce is recording."),
            notice("n1", "returned"),
            text("m2", "Peirce finished."),
          ],
          labels: ["Completed Peirce"],
        },
        {
          shape: "before a wake marker",
          continued: true,
          items: [
            tool(1, "spawn_agent"),
            notice("n1", "delegated"),
            text("m1", "Waiting on Peirce."),
            notice("n2", "returned"),
            {
              kind: "reasoning",
              itemId: null,
              text: "Reading the result.",
              duration: 2,
            } satisfies RenderItem,
          ],
          labels: ["Started Peirce", "Completed Peirce"],
        },
        {
          shape: "opening a woken response",
          continued: false,
          items: [
            notice("n1", "returned"),
            text("m1", "Peirce reported back."),
            tool(1, "Bash"),
            text("m2", "The clip checks out."),
          ],
          labels: ["Completed Peirce"],
        },
      ])("folds a notice run into the nearest work, $shape", ({ continued, items, labels }) => {
        render(
          <MemoryRouter>
            <BlockRenderer
              items={items}
              sessionStatus="idle"
              continued={continued}
              workedForS={42}
            />
          </MemoryRouter>,
        );
        expect(noticeLabels()).toEqual([]);
        // One timed row: the notices add no row of their own.
        fireEvent.click(screen.getByRole("button", { name: "Worked for 42s" }));
        expect(noticeLabels()).toEqual(labels);
      });

      it("keeps notices visible in a turn with no work to fold them into", () => {
        renderTurn([
          text("m1", "Peirce is recording."),
          notice("n1", "returned"),
          text("m2", "Peirce finished."),
        ]);
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(noticeLabels()).toEqual(["Completed Peirce"]);
      });

      it("keeps a terminal error unfolded when a notice lands after it", () => {
        renderTurn([
          text("m0", "Trying the build."),
          tool(1, "Bash"),
          { kind: "error", itemId: "err_1", source: "", code: "server_error", message: "Failed." },
          notice("n1", "returned"),
        ]);
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(noticeLabels()).toEqual(["Completed Peirce"]);
      });

      it("streams a woken lead's unnamed output after its settled fold", () => {
        const settled = [tool(1, "spawn_agent"), text("m1", "Waiting on Peirce.")];
        // A native bubble's lifecycle always reads completed; only the session status moves.
        const view = (items: RenderItem[], sessionStatus: "idle" | "running") => (
          <MemoryRouter>
            <BlockRenderer
              items={items}
              sessionStatus={sessionStatus}
              turnLifecycle="completed"
              isLastAssistant
            />
          </MemoryRouter>
        );
        const { rerender } = render(view(settled, "idle"));
        expect(screen.getByRole("button", { name: "Worked" })).toBeDefined();
        // The result wakes the lead, whose first reasoning has no committed item yet.
        const reasoning: RenderItem = {
          kind: "reasoning",
          itemId: null,
          text: "Reading Peirce's result.",
          duration: undefined,
        };
        rerender(view([...settled, notice("n1", "returned"), reasoning], "running"));
        expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
          "aria-expanded",
          "false",
        );
        expect(noticeLabels()).toEqual(["Completed Peirce"]);
        expect(screen.getByText("Reading Peirce's result.")).toBeDefined();
      });
    });

    it("never folds the last assistant bubble while the session is running", async () => {
      // A mid-turn (re)connect can miss the edge that names the turn, so
      // the LIVE turn's lifecycle reads "completed" — folding it made the
      // trace collapse and reopen as its tail alternated between text and
      // tools (the codex flicker). While the session runs, the last
      // bubble stays expanded; the terminal status edge folds it.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Checking the CLI.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "Found it.", final: true },
      ];
      const view = (status: "running" | "idle") => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={items}
            sessionStatus={status}
            turnLifecycle="completed"
            isLastAssistant
          />
        </FileViewerContext.Provider>
      );
      const { rerender } = render(view("running"));
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Checking the CLI.")).toBeDefined();

      // The session's terminal edge lands → the fold forms (after the
      // settle debounce).
      rerender(view("idle"));
      await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
          "aria-expanded",
          "false",
        ),
      );
      expect(screen.getByText("Checking the CLI.")).toBeDefined();
    });

    it("keeps a shown fold through a scheduled wake's running edge", async () => {
      // A /loop iteration ends, folds, and minutes later a cron/wakeup
      // firing flips the session to running while this settled bubble is
      // still the last one (the new turn has no items yet). The shown
      // fold must hold through that item-less gap instead of popping
      // open every iteration.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Polling CI.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "All green this round.", final: true },
      ];
      const view = (status: "running" | "idle") => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={items}
            sessionStatus={status}
            turnLifecycle="completed"
            isLastAssistant
            showsWorking={status === "running"}
          />
        </FileViewerContext.Provider>
      );
      const { rerender } = render(view("idle"));
      await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());
      expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );

      rerender(view("running"));
      expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      // Structural, not timing: the fold stays across further renders.
      rerender(view("running"));
      expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.getByText("Polling CI.")).toBeDefined();
    });

    it("a revive clears the latch and restores live-turn suppression", async () => {
      // If this bubble's OWN turn goes live again (a stray idle's
      // revive), the trace re-expands, and a later mid-turn settled
      // misread goes back to being suppressed — the latch must not
      // carry across a revive and resurrect the codex flicker.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Working through it.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "Done for now.", final: true },
      ];
      const view = (lifecycle: "completed" | "streaming", status: "running" | "idle") => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={items}
            sessionStatus={status}
            turnLifecycle={lifecycle}
            isLastAssistant
          />
        </FileViewerContext.Provider>
      );
      const { rerender } = render(view("completed", "idle"));
      await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());

      // The turn revives — trace expands immediately.
      rerender(view("streaming", "running"));
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Working through it.")).toBeDefined();

      // A settled misread while the session still runs stays suppressed.
      rerender(view("completed", "running"));
      await new Promise((resolve) => {
        setTimeout(resolve, 700);
      });
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
    });

    it("holds the mount fold over a just-active trace so a live edge can cancel it", () => {
      // A reload can land inside a step-wise turn's between-step gap,
      // where the snapshot reads settled although the turn continues.
      // Folding instantly then unfolding on the next step's running edge
      // was the reported flash — a recent trace waits out the longer
      // mount debounce instead.
      vi.useFakeTimers();
      try {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Checking the CLI.", final: true },
          tool(1, "Bash"),
          { kind: "text", itemId: "m1", text: "Approved; continuing.", final: true },
        ];
        const view = (status: "idle" | "running") => (
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer
              items={items}
              sessionStatus={status}
              turnLifecycle="completed"
              isLastAssistant
              lastActivityAtS={Date.now() / 1000 - 2}
            />
          </FileViewerContext.Provider>
        );
        const { rerender } = render(view("idle"));
        // No instant fold, and none 1s in — the mount debounce is holding.
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        act(() => vi.advanceTimersByTime(1_000));
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();

        // The next step's running edge lands → the fold is cancelled.
        rerender(view("running"));
        act(() => vi.advanceTimersByTime(5_000));
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        expect(screen.getByText("Checking the CLI.")).toBeDefined();
      } finally {
        vi.useRealTimers();
      }
    });

    it("folds a just-active trace after the mount debounce when nothing follows", () => {
      vi.useFakeTimers();
      try {
        const items: RenderItem[] = [
          { kind: "text", itemId: "m0", text: "Narration.", final: true },
          tool(1),
          { kind: "text", itemId: "m1", text: "The answer.", final: true },
        ];
        render(
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer
              items={items}
              sessionStatus="idle"
              turnLifecycle="completed"
              isLastAssistant
              lastActivityAtS={Date.now() / 1000 - 2}
            />
          </FileViewerContext.Provider>,
        );
        expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
        act(() => vi.advanceTimersByTime(3_500));
        expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      } finally {
        vi.useRealTimers();
      }
    });

    it("mounts an OLD settled trace already folded, with no delay", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Narration.", final: true },
        tool(1),
        { kind: "text", itemId: "m1", text: "The answer.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={items}
            sessionStatus="idle"
            turnLifecycle="completed"
            isLastAssistant
            lastActivityAtS={Date.now() / 1000 - 3600}
          />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.getByText("Narration.")).toBeDefined();
    });

    it("never folds the last bubble while an elicitation is parked, even if all else reads settled", async () => {
      // Reload while parked on an approval: a step-wise turn's snapshot
      // names the STEP id (not the items' thread id), so the trace's
      // lifecycle reads "completed" AND the session status can read
      // settled — but the pending card proves the turn is still in
      // flight. Folding here collapsed the partial work into a
      // premature "Worked for" row.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Checking the CLI.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "Need approval next.", final: true },
      ];
      const view = (parked: boolean) => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={items}
            sessionStatus="idle"
            turnLifecycle="completed"
            isLastAssistant
            hasPendingElicitation={parked}
          />
        </FileViewerContext.Provider>
      );
      const { rerender } = render(view(true));
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Checking the CLI.")).toBeDefined();

      // Card answered and the turn settles → the fold forms.
      rerender(view(false));
      await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());
    });

    it("folds an earlier (non-last) settled bubble even while the session runs", () => {
      // Only the LAST bubble can be the live turn; prior turns fold as
      // usual while a later turn streams.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Old narration.", final: true },
        tool(1),
        { kind: "text", itemId: "m1", text: "Old answer.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={items}
            sessionStatus="running"
            turnLifecycle="completed"
            isLastAssistant={false}
          />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
    });

    it("folds a turn whose reasoning burst lands after the answer", () => {
      // Codex opens a reasoning section as the turn ends, so the item
      // arrives AFTER the final message. Reasoning is process, never the
      // answer — without peeling it the turn stayed expanded live while a
      // reload (where the transient item is absent) folded the same turn.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Checking the CLI.", final: true },
        tool(1, "Bash"),
        { kind: "text", itemId: "m1", text: "Server started on 8838.", final: true },
        {
          kind: "reasoning",
          itemId: null,
          text: "Finishing checks.\n\nAll green.",
          duration: undefined,
        },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" turnLifecycle="completed" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      // Both messages stay visible while the tool and trailing reasoning fold.
      expect(screen.getByText("Server started on 8838.")).toBeDefined();
      expect(screen.getByText("Checking the CLI.")).toBeDefined();
      expect(screen.queryByText("All green.")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Worked" }));
      fireEvent.click(screen.getByRole("button", { name: "Thinking: Finishing checks." }));
      expect(screen.getByText("All green.")).toBeDefined();
    });

    it("never folds a bubble made only of streaming artifacts", () => {
      // Codex splits an in-flight turn into fragments: a reasoning burst
      // (no item id yet) plus a `live:` narration preview. Their
      // synthetic response id never matches activeResponse, so the
      // walker labels them "completed" and this one folded mid-turn —
      // then the fold vanished when the authoritative item replaced the
      // preview. That flicker is what oscillated on screen.
      const items: RenderItem[] = [
        { kind: "reasoning", itemId: null, text: "Planning server startup", duration: 1 },
        { kind: "text", itemId: "live:msg_1", text: "I'll check the CLI shape.", final: false },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="running" turnLifecycle="completed" />
        </FileViewerContext.Provider>,
      );
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("I'll check the CLI shape.")).toBeDefined();
    });

    it("leaves a continued fragment that ran nothing expanded", () => {
      // Streaming splits a turn into fragments (a reasoning burst, a
      // narration preview) that are `continued` by the rest of the turn.
      // Folding those produced a lone "Worked" row with nothing behind
      // it — and they flipped folded/unfolded as fragments merged away.
      const items: RenderItem[] = [
        { kind: "reasoning", itemId: "r0", text: "Thinking it over.", duration: 1 },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" continued />
        </FileViewerContext.Provider>,
      );
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
    });

    it("still leaves a tool-only, uncontinued turn expanded", () => {
      const items: RenderItem[] = [tool(1, "Agent")];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" continued={false} />
        </FileViewerContext.Provider>,
      );
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Called 1 tool")).toBeDefined();
    });

    it("mounts the fold OPEN when the turn settles on screen, then closes it", async () => {
      // The smooth-collapse contract: a turn that settles while the user
      // watches keeps its trace mounted for one frame so it can animate
      // into the row, instead of a tall block vanishing instantly.
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Looking around.", final: true },
        tool(1),
        { kind: "text", itemId: "m1", text: "All done.", final: true },
      ];
      const view = (lifecycle: "streaming" | "completed") => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="running" turnLifecycle={lifecycle} />
        </FileViewerContext.Provider>
      );
      const { rerender } = render(view("streaming"));
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();

      rerender(view("completed"));
      // The fold waits out the settle debounce (absorbing transient
      // settled reads), then appears — trace still on screen until it
      // mounts open and closes itself.
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Looking around.")).toBeDefined();
      await waitFor(() => expect(screen.getByTestId("turn-worked-fold")).toBeDefined());
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
          "aria-expanded",
          "false",
        ),
      );
      expect(screen.getByText("Looking around.")).toBeDefined();
      expect(screen.getByText("All done.")).toBeDefined();
    });

    it.each([true, false])(
      "settles a compact row in place and animates a taller trace (compact: %s)",
      async (compact) => {
        // Hold the mount-open frame: the fold closes in the next animation frame.
        const raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation(() => 0);
        const measure = vi
          .spyOn(HTMLElement.prototype, "getBoundingClientRect")
          .mockImplementation(function (this: HTMLElement) {
            return new DOMRect(
              0,
              0,
              200,
              this.parentElement?.classList.contains("turn-fold-content") && !compact ? 96 : 28,
            );
          });
        try {
          const items: RenderItem[] = [
            tool(1),
            { kind: "text", itemId: "m1", text: "Done.", final: true },
          ];
          const view = (lifecycle: "streaming" | "completed") => (
            <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
              <BlockRenderer items={items} sessionStatus="running" turnLifecycle={lifecycle} />
            </FileViewerContext.Provider>
          );
          const { rerender } = render(view("streaming"));
          rerender(view("completed"));
          const trigger = await screen.findByRole("button", { name: "Worked" });
          expect(trigger).toHaveAttribute("aria-expanded", String(!compact));
          expect(screen.queryByTestId("turn-worked-fold-pin-line")).toBeNull();
          expect(trigger.closest(".turn-fold-row")?.classList.contains("turn-fold-row-enter")).toBe(
            !compact,
          );

          if (!compact) fireEvent.click(trigger);
          fireEvent.click(trigger);
          expect(trigger).toHaveAttribute("aria-expanded", "true");
          expect(screen.getByTestId("turn-worked-fold-pin-line")).toBeDefined();
          expect(trigger.closest(".turn-fold-row")).not.toHaveClass("turn-fold-row-enter");
        } finally {
          raf.mockRestore();
          measure.mockRestore();
        }
      },
    );

    it("still closes a fold that re-renders before its closing frame", async () => {
      const frames: (FrameRequestCallback | null)[] = [];
      const raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
        frames.push(callback);
        return frames.length;
      });
      const caf = vi.spyOn(window, "cancelAnimationFrame").mockImplementation((id) => {
        frames[id - 1] = null;
      });
      try {
        const items: RenderItem[] = [
          tool(1),
          { kind: "text", itemId: "m1", text: "Done.", final: true },
        ];
        const view = (lifecycle: "streaming" | "completed") => (
          <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
            <BlockRenderer items={[...items]} sessionStatus="running" turnLifecycle={lifecycle} />
          </FileViewerContext.Provider>
        );
        const { rerender } = render(view("streaming"));
        rerender(view("completed"));
        const trigger = await screen.findByRole("button", { name: "Worked" });
        rerender(view("completed"));
        act(() => frames.splice(0).forEach((callback) => callback?.(0)));
        expect(trigger).toHaveAttribute("aria-expanded", "false");
        expect(trigger).toBeVisible();
      } finally {
        raf.mockRestore();
        caf.mockRestore();
      }
    });

    it("mounts settled history already collapsed (nothing to animate)", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Looking around.", final: true },
        tool(1),
        { kind: "text", itemId: "m1", text: "All done.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" turnLifecycle="completed" />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByTestId("turn-worked-fold")).toBeDefined();
      expect(screen.getByRole("button", { name: "Worked" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.getByText("Looking around.")).toBeDefined();
    });

    it("does not fold an all-text turn", () => {
      const items: RenderItem[] = [
        { kind: "text", itemId: "m0", text: "Just an answer.", final: true },
      ];
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </FileViewerContext.Provider>,
      );
      expect(screen.queryByTestId("turn-worked-fold")).toBeNull();
      expect(screen.getByText("Just an answer.")).toBeDefined();
    });
  });

  describe("math rendering", () => {
    it("normalizes explicit TeX delimiters outside code", () => {
      expect(normalizeExplicitMathDelimiters(String.raw`中文 \(\sqrt{x}\) 文本`)).toBe(
        String.raw`中文 $$\sqrt{x}$$ 文本`,
      );
      expect(normalizeExplicitMathDelimiters(String.raw`\[\sqrt{x}\]`)).toBe(
        String.raw`$$\sqrt{x}$$`,
      );
      expect(normalizeExplicitMathDelimiters(String.raw`\`\(\sqrt{x}\)\``)).toBe(
        String.raw`\`\(\sqrt{x}\)\``,
      );
      expect(
        normalizeExplicitMathDelimiters(["```", String.raw`\(\sqrt{x}\)`, "```"].join("\n")),
      ).toBe(["```", String.raw`\(\sqrt{x}\)`, "```"].join("\n"));
    });

    it("leaves LaTeX line breaks inside existing display math untouched", () => {
      // `\\[1em]` is a spaced line break, not an explicit display-math opener;
      // converting its `\[` to `$$` would corrupt the already-`$$`-delimited block.
      const aligned = String.raw`$$\begin{aligned} a &= b \\[1em] c &= d \end{aligned}$$`;
      expect(normalizeExplicitMathDelimiters(aligned)).toBe(aligned);
    });

    it("does not convert delimiters already inside a dollar-math span", () => {
      const span = String.raw`$$\[x\]$$`;
      expect(normalizeExplicitMathDelimiters(span)).toBe(span);
    });

    it("skips normalization inside multi-backtick inline code", () => {
      const doubleTick = "``" + String.raw`\(x\)` + "``";
      expect(normalizeExplicitMathDelimiters(doubleTick)).toBe(doubleTick);
    });

    it("leaves prose dollar amounts verbatim", () => {
      expect(normalizeExplicitMathDelimiters("it costs $5 or $10")).toBe("it costs $5 or $10");
      // Delimiters after the currency text still normalize — the lone `$` didn't
      // flip the math-span toggle.
      expect(normalizeExplicitMathDelimiters(String.raw`$5 then \(x\)`)).toBe(
        String.raw`$5 then $$x$$`,
      );
    });

    it("does not double-escape an already-escaped dollar", () => {
      expect(normalizeExplicitMathDelimiters(String.raw`\$5`)).toBe(String.raw`\$5`);
    });

    it("detects indented code fences per CommonMark", () => {
      const indentedFence = ["   ```", String.raw`\(\sqrt{x}\)`, "   ```"].join("\n");
      expect(normalizeExplicitMathDelimiters(indentedFence)).toBe(indentedFence);
    });

    it("keeps a mismatched fence marker inside a code block as literal text", () => {
      // A `~~~` line inside a ``` block does not close it (CommonMark requires
      // the same fence char), so delimiters there must stay verbatim.
      const block = ["```", "~~~", String.raw`\(\sqrt{x}\)`, "```"].join("\n");
      expect(normalizeExplicitMathDelimiters(block)).toBe(block);
    });

    it("loads required Streamdown and KaTeX styles at the app entrypoint", () => {
      // KaTeX's DOM is mostly positioned spans. Without its stylesheet, radicals
      // and fractions can leave only the root bar/outer shell visible while the
      // radicand appears missing. Keep this as a source-level guard because
      // jsdom cannot catch visual CSS layout failures. Resolve relative to this
      // file (not process.cwd()) so the test is independent of the runner's dir.
      const srcDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
      const entrypoints = ["main.tsx", "embed.tsx"].map((file) =>
        readFileSync(path.join(srcDir, file), "utf8"),
      );
      const indexCss = readFileSync(path.join(srcDir, "index.css"), "utf8");

      for (const source of entrypoints) {
        expect(source).toContain('import "katex/dist/katex.min.css"');
        expect(source).toContain('import "streamdown/styles.css"');
      }
      expect(indexCss).toContain('@source "../node_modules/streamdown/dist/*.js"');
    });

    it("renders prose dollars as literal text, not math", async () => {
      // `$/PR` and `$/session` are the shape that broke: a `$` before a slash is
      // neither currency-with-a-digit nor a SCREAMING_CASE variable, so the old
      // escaping heuristics missed them and single-dollar math paired them up,
      // rendering the words between as letter-by-letter math soup.
      const prose = "Costs $/PR versus $/session, a 60% saving on $LLM_API_KEY calls.";
      const { container } = renderMarkdownText(prose);

      await waitFor(() => expect(container.textContent).toContain("60%"));
      expect(container.querySelector(".katex")).toBeNull();
      expect(container.textContent).toContain(prose);
    });

    it("renders an explicit inline TeX span inline, not as a display block", async () => {
      // `\(…\)` normalizes to `$$…$$`, which is a display block only when it
      // opens its own line; mid-paragraph it must stay inline math.
      const { container } = renderMarkdownText(String.raw`the value \(\sqrt{x + 1}\) holds`);

      await waitFor(() => expect(container.querySelector(".katex")).not.toBeNull());
      expect(container.querySelector(".katex-display")).toBeNull();
      expect(container.textContent).toContain("the value");
      expect(container.textContent).toContain("holds");
    });

    it("renders radicals, fractions, and superscripts without dropping the radicand", async () => {
      const { container } = renderMarkdownText(
        String.raw`$$x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}$$`,
      );

      await waitFor(() => expect(container.querySelector(".katex")).not.toBeNull());
      const katex = container.querySelector(".katex") as HTMLElement;

      expect(katex.querySelector(".mfrac")).not.toBeNull();
      expect(katex.querySelector(".sqrt")).not.toBeNull();
      expect(katex.querySelector(".vlist")).not.toBeNull();
      expect(katex.textContent).toContain("b");
      expect(katex.textContent).toContain("2");
      expect(katex.textContent).toContain("4");
      expect(katex.textContent).toContain("a");
      expect(katex.textContent).toContain("c");
    });

    it("renders multi-term square roots used by distance formulas", async () => {
      const { container } = renderMarkdownText(
        String.raw`$$d = \sqrt{(x_2 - x_1)^2 + (y_2 - y_1)^2}$$`,
      );

      await waitFor(() => expect(container.querySelector(".katex")).not.toBeNull());
      const katex = container.querySelector(".katex") as HTMLElement;

      expect(katex.querySelector(".sqrt")).not.toBeNull();
      expect(katex.textContent).toContain("x");
      expect(katex.textContent).toContain("y");
      expect(katex.textContent).toContain("1");
      expect(katex.textContent).toContain("2");
    });

    it("keeps invalid math visible instead of swallowing the message", async () => {
      const { container } = renderMarkdownText(String.raw`$$\sqrt{$$`);

      await waitFor(() => {
        expect(container.textContent).toContain("\\sqrt");
      });
      expect(container.textContent).not.toBe("");
    });

    it("recovers from an incomplete streamed radical to the final KaTeX output", async () => {
      const streamingItem = (text: string): RenderItem[] => [
        { kind: "text", itemId: null, text, final: false },
      ];
      const renderStreamingMath = (text: string) => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer items={streamingItem(text)} sessionStatus="running" />
        </FileViewerContext.Provider>
      );

      const { container, rerender } = render(renderStreamingMath(String.raw`$$\sqrt{`));
      await waitFor(() => expect(container.textContent).toContain("\\sqrt"));

      rerender(renderStreamingMath(String.raw`$$\sqrt{x + 1}$$`));

      await waitFor(() => expect(container.querySelector(".katex")).not.toBeNull());
      const katex = container.querySelector(".katex") as HTMLElement;
      expect(katex.querySelector(".sqrt")).not.toBeNull();
      expect(katex.textContent).toContain("x");
      expect(katex.textContent).toContain("1");
    });
  });

  // Proves the markdown throttle is actually wired into the render path (not
  // just unit-tested in isolation): a regression that drops `useThrottledValue`
  // from `FilePathAwareMessageResponse` would let the live bubble re-parse on
  // every commit, turning the "not yet CHARLIE" assertion red.
  describe("streaming markdown throttle", () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    // A streaming text item (itemId null → stable `text:<index>` key, so the
    // same throttle instance persists across re-renders as the text grows).
    const streamingText = (text: string): RenderItem[] => [
      { kind: "text", itemId: null, text, final: false },
    ];
    const renderStreaming = (text: string) => (
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={streamingText(text)} sessionStatus="running" />
      </FileViewerContext.Provider>
    );

    it("defers re-parse of a within-window change, then converges to the latest", () => {
      const { rerender, container } = render(renderStreaming("ALPHA"));
      expect(container.textContent).toContain("ALPHA");

      // First change after mount emits immediately (snappy first-token paint).
      act(() => {
        rerender(renderStreaming("ALPHA BRAVO"));
      });
      expect(container.textContent).toContain("BRAVO");

      // A further change within the throttle window must NOT re-parse yet —
      // this is the assertion that fails if the throttle is removed (the bubble
      // would re-parse on the commit and show CHARLIE immediately).
      act(() => {
        rerender(renderStreaming("ALPHA BRAVO CHARLIE"));
        vi.advanceTimersByTime(20);
      });
      expect(container.textContent).toContain("BRAVO");
      expect(container.textContent).not.toContain("CHARLIE");

      // Past the window → the trailing flush re-parses with the latest text.
      act(() => {
        vi.advanceTimersByTime(100);
      });
      expect(container.textContent).toContain("CHARLIE");
    });

    it("keeps a Mermaid fence's source while the shown text trails the turn's end", () => {
      const open = "Flow:\n\n```mermaid\nflowchart LR\n  Alpha --> Beta\n";
      const view = (text: string, sessionStatus: "running" | "idle") => (
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={[{ kind: "text", itemId: null, text, final: false, streamKey: "text#0" }]}
            sessionStatus={sessionStatus}
          />
        </FileViewerContext.Provider>
      );
      const { rerender, container } = render(view("Flow:", "running"));
      act(() => rerender(view(open, "running")));
      // The turn ends within the throttle window, before the fence's close is shown.
      act(() => rerender(view(`${open}\`\`\`\n\nDone.`, "idle")));
      expect(container.querySelector('[data-streamdown="code-block"]')).toHaveTextContent(
        "Alpha --> Beta",
      );
      expect(container.querySelector(".chat-mermaid")).toBeNull();

      act(() => vi.advanceTimersByTime(100));
      expect(container).toHaveTextContent("Done.");
      expect(container.querySelector(".chat-mermaid")).not.toBeNull();
    });
  });

  // A text block carrying a ~50KB unbroken base64 data URL (an
  // image block accidentally serialized into the text stream) froze the tab —
  // the full markdown pipeline parsed it and the browser tried to lay out one
  // unbreakable ~50K-char line. The renderer now routes a pathological block to
  // a plain, break-anywhere fallback that bypasses markdown.
  describe("pathological text guard", () => {
    const renderText = (text: string) =>
      render(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={[{ kind: "text", itemId: "t1", text, final: true }]}
            sessionStatus="idle"
          />
        </FileViewerContext.Provider>,
      );

    it("keeps message typography for assistant prose over 50K characters", () => {
      const text = "Long assistant prose. ".repeat(2_500);
      const { container } = renderText(text);

      const fallback = container.querySelector(".break-all");
      expect(fallback).toHaveClass(
        "chat-markdown",
        "text-message",
        "font-mono",
        "whitespace-pre-wrap",
      );
      expect(fallback).not.toHaveClass("text-sm");
      expect(fallback!.textContent).toBe(text);
    });

    it("keeps the small-text default for non-message callers", () => {
      const { container } = render(
        <FilePathAwareMessageResponse className="text-muted-foreground">
          {"Long non-message prose. ".repeat(2_500)}
        </FilePathAwareMessageResponse>,
      );

      expect(container.querySelector(".break-all")).toHaveClass(
        "text-sm",
        "font-mono",
        "whitespace-pre-wrap",
        "text-muted-foreground",
      );
    });

    it("renders a giant unbroken token via the break-anywhere fallback", () => {
      // A long base64-ish token with no whitespace — exactly the freezing
      // blob shape. It must land in the plain fallback (a `break-all` element), not
      // the markdown pipeline, so the layout engine has break opportunities.
      const blob = `data:image/png;base64,${"A".repeat(10_000)}`;
      const { container } = renderText(blob);

      const el = container.querySelector(".break-all");
      expect(el).not.toBeNull();
      // The text is shown in full (under the 200K display cap) — no elision.
      expect(el!.textContent).toContain(blob);
      expect(el!.textContent).not.toContain("more characters not shown");
    });

    it("elides a payload past the plaintext display cap", () => {
      // 250K is chosen to sit above the 200K MAX_PLAINTEXT_DISPLAY_LENGTH cap so
      // it exercises the elision path: the DOM node must not grow without bound,
      // so the tail past 200K is dropped and an elision marker appended.
      const blob = "x".repeat(250_000);
      const { container } = renderText(blob);

      const el = container.querySelector(".break-all");
      expect(el).not.toBeNull();
      expect(el!.textContent).toContain("more characters not shown");
      // Painted text is 200K shown + a short marker — strictly less than the
      // full 250K input. A regression that dropped the cap would render all 250K.
      expect(el!.textContent!.length).toBeLessThan(250_000);
    });

    // ~9K chars, percent-encoded, so the URL alone is one unbroken run past the limit.
    // `rawQueryUrl` is the same shape with the query's brackets and parens left unencoded.
    const longAlertUrl = `https://tool.example.com/alerts/backtest?alert_name=SomeAlert&expr=${"sum%28rate%28x%5B5m%5D%29%29%20%3E%200%20".repeat(220)}&for=2m&run=true`;
    const rawQueryUrl = `https://tool.example.com/graph?g0.expr=${"sum(rate(x[5m]))%20%3E%200%20or%20".repeat(260)}&g0.tab=0`;

    it.each([
      ["in a list item", longAlertUrl, `Alerts:\n\n1. [SomeAlert (for 2m)](${longAlertUrl})\n`],
      [
        "in a table cell",
        longAlertUrl,
        `| Alert | State |\n| --- | --- |\n| [SomeAlert (for 2m)](${longAlertUrl}) | firing |`,
      ],
      [
        "with unencoded brackets in the URL",
        // Markdown percent-encodes `[` and `]` in hrefs; the parens stay as written.
        rawQueryUrl.replaceAll("[", "%5B").replaceAll("]", "%5D"),
        `1. [SomeAlert (for 2m)](${rawQueryUrl})`,
      ],
    ])("renders a link whose long URL only fills the href, %s", async (_label, url, text) => {
      const { container } = render(
        <TestProviders queryClient={new QueryClient()} fileViewerContext={FILE_VIEWER_NOOP}>
          <BlockRenderer
            items={[{ kind: "text", itemId: "t1", text, final: true }]}
            sessionStatus="idle"
          />
        </TestProviders>,
      );

      expect(container.querySelector(".break-all")).toBeNull();
      const link = await screen.findByRole("link", { name: "SomeAlert (for 2m)" });
      expect(link).toHaveAttribute("href", url);
    });

    it("parses a streaming message's unfinished long link at most once per throttle window", async () => {
      vi.useFakeTimers();
      const parse = vi.spyOn(linkDestinationParser, "parse");
      try {
        const queryClient = new QueryClient();
        const finished = `Alerts:\n\n1. [SomeAlert (for 2m)](${longAlertUrl})`;
        const view = (text: string, final: boolean) => (
          <TestProviders queryClient={queryClient} fileViewerContext={FILE_VIEWER_NOOP}>
            <BlockRenderer
              items={[{ kind: "text", itemId: "t1", text, final }]}
              sessionStatus={final ? "idle" : "running"}
            />
          </TestProviders>
        );
        // Each commit adds ~100 chars of a URL that is already past the run limit.
        const { rerender, container } = render(view(finished.slice(0, 7_000), false));
        for (let end = 7_100; end < 9_000; end += 100) {
          rerender(view(finished.slice(0, end), false));
        }
        expect(parse).toHaveBeenCalled();
        expect(parse.mock.calls.length).toBeLessThanOrEqual(2);

        rerender(view(finished, true));
        await act(async () => {
          await vi.advanceTimersByTimeAsync(200);
        });
        vi.useRealTimers();
        const link = await screen.findByRole("link", { name: "SomeAlert (for 2m)" });
        expect(link).toHaveAttribute("href", longAlertUrl);
        expect(container.querySelector(".break-all")).toBeNull();
      } finally {
        parse.mockRestore();
        vi.useRealTimers();
      }
    });

    it.each([
      ["a link inside link text", `[[a](https://example.com)](${longAlertUrl})`],
      ["a link inside $$ math", `$$[a](${longAlertUrl})$$`],
    ])("still falls back for %s", (_label, text) => {
      const { container } = renderText(text);

      expect(container.querySelector(".break-all")).not.toBeNull();
    });

    it("leaves normal prose on the markdown path (no fallback)", async () => {
      // A short, whitespace-broken string is NOT pathological — it must still
      // flow through markdown. The `**bold**` proves it: Streamdown renders the
      // emphasis as a `data-streamdown="strong"` span, which the plain break-all
      // fallback never would. So this fails both if the fallback wrongly fires
      // AND if the guard somehow routed normal prose to plaintext.
      const { container } = renderText("This is a **perfectly** normal message.");

      expect(container.querySelector(".break-all")).toBeNull();
      // Wait for Streamdown to parse the markdown, then confirm the emphasis
      // became its strong span (proving the markdown path actually ran).
      const strong = await screen.findByText("perfectly", {
        selector: '[data-streamdown="strong"]',
      });
      expect(strong).not.toBeNull();
    });
  });

  it("renders fenced code blocks inside a <pre> wrapper", async () => {
    // Regression: the file-path-aware override used to live in Streamdown's
    // `code` slot, which fires for both inline AND fenced blocks. The block
    // fallback returned a bare <code>, stripping the <pre> wrapper and
    // collapsing whitespace. The override now lives in the `inlineCode`
    // slot so fenced blocks keep Streamdown's default rendering.
    const items: RenderItem[] = [
      {
        kind: "text",
        itemId: "t1",
        text: "Here is some code:\n\n```python\ndef foo():\n    return 1\n```\n",
        final: true,
      },
    ];
    render(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BlockRenderer items={items} sessionStatus="idle" />
      </FileViewerContext.Provider>,
    );
    // Wait for Streamdown to finish parsing the (streamed) markdown.
    const pre = await screen.findByText(/def foo/, { selector: "pre, pre *" });
    expect(pre.closest("pre")).not.toBeNull();
  });
});

// ── Inline file-path linkification ───────────────────────────────────────────
//
// Inline-code spans that name a real workspace file become clickable links
// that open the FileViewer. Coverage was previously gated on the agent
// *changed-files* list, so a file the agent only *referenced* (present on
// disk but not modified this session) rendered as inert code. These tests
// pin the broader rule: any path-shaped span pointing at a file that exists
// in the workspace is linkified, verified against the runner filesystem API.

const EXISTING_PATH = "projects/dais-2026-outlines/foo.md";
const EXISTING_PARENT = "projects/dais-2026-outlines";

function dirListingResponse(parent: string, names: string[]): Response {
  return {
    ok: true,
    status: 200,
    json: async () => ({
      object: "list",
      data: names.map((name) => ({
        id: `${parent}/${name}`,
        name,
        path: `${parent}/${name}`,
        type: "file",
        bytes: 10,
        modified_at: 1,
      })),
      has_more: false,
    }),
  } as unknown as Response;
}

/** Root-directory listing: entries carry bare-basename paths (no parent). */
function rootListingResponse(names: string[]): Response {
  return {
    ok: true,
    status: 200,
    json: async () => ({
      object: "list",
      data: names.map((name) => ({
        id: name,
        name,
        path: name,
        type: "file",
        bytes: 10,
        modified_at: 1,
      })),
      has_more: false,
    }),
  } as unknown as Response;
}

const NOT_FOUND_RESPONSE = {
  ok: false,
  status: 404,
  statusText: "Not Found",
  json: async () => ({ error: { code: "not_found" } }),
} as unknown as Response;

interface TestFileViewerContext {
  openFile: (path: string) => void;
  openGithubTab: () => void;
  isChangedPath: (path: string) => boolean;
  conversationId: string | undefined;
  workspaceRoot: string | null;
  workspaceHome: string | null;
}

function TestProviders({
  children,
  queryClient,
  fileViewerContext,
}: {
  children: ReactNode;
  queryClient: QueryClient;
  fileViewerContext: TestFileViewerContext;
}) {
  return (
    <QueryClientProvider client={queryClient}>
      <FileViewerContext.Provider value={fileViewerContext}>{children}</FileViewerContext.Provider>
    </QueryClientProvider>
  );
}

function renderMessage(
  text: string,
  ctx: {
    openFile: (path: string) => void;
    isChangedPath: (path: string) => boolean;
    conversationId: string | undefined;
    workspaceRoot?: string | null;
    workspaceHome?: string | null;
  },
) {
  const fullCtx: TestFileViewerContext = {
    openGithubTab: () => {},
    workspaceRoot: null,
    workspaceHome: null,
    ...ctx,
  };
  const items: RenderItem[] = [{ kind: "text", itemId: "t1", text, final: true }];
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 0 } },
  });
  return render(
    <TestProviders queryClient={qc} fileViewerContext={fullCtx}>
      <BlockRenderer items={items} sessionStatus="idle" />
    </TestProviders>,
  );
}

describe("BlockRenderer inline file-path linkification", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.resetAllMocks();
  });

  it("linkifies a file that exists in the workspace but was not agent-changed", async () => {
    // Repro for the reported bug: the file is real (present on disk) but not
    // in the changed-files list, so the old changed-files-only gate left it as
    // plain code. It must now resolve via the filesystem existence check.
    fetchMock.mockResolvedValue(dirListingResponse(EXISTING_PARENT, ["foo.md"]));
    const openFile = vi.fn();
    renderMessage(`I added this to \`${EXISTING_PATH}\` already.`, {
      openFile,
      isChangedPath: () => false,
      conversationId: "conv_1",
    });

    // The span becomes a clickable button once the parent-dir listing
    // confirms the file exists. A failure here means the existence check
    // didn't run or didn't linkify a real, unchanged workspace file.
    const link = await screen.findByRole("button", { name: EXISTING_PATH });
    link.click();
    expect(openFile).toHaveBeenCalledWith(EXISTING_PATH);

    // Existence is checked by listing the PARENT directory, not by reading
    // the file content or walking the whole tree.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toContain(`/filesystem/${EXISTING_PARENT}`);
  });

  it("leaves a path-shaped span as plain code when no such file exists", async () => {
    // Parent dir listing comes back 404 (or without the file) → not a real
    // file → must stay inert code, never a link. Guards against linkifying
    // every path-shaped string.
    fetchMock.mockResolvedValue(NOT_FOUND_RESPONSE);
    const openFile = vi.fn();
    renderMessage("See `projects/ghost/missing.md` for details.", {
      openFile,
      isChangedPath: () => false,
      conversationId: "conv_1",
    });

    // The existence check must have fired (path-shaped) and resolved negative.
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const span = await screen.findByText("projects/ghost/missing.md");
    expect(span.tagName).toBe("CODE");
    expect(screen.queryByRole("button", { name: "projects/ghost/missing.md" })).toBeNull();
  });

  it("links an agent-changed file without any filesystem round-trip", async () => {
    // Changed files are known synchronously (and may be uncommitted or
    // deleted), so they must linkify with zero network calls — the fast path.
    const openFile = vi.fn();
    renderMessage("Edited `src/app/main.ts` just now.", {
      openFile,
      isChangedPath: (p) => p === "src/app/main.ts",
      conversationId: "conv_1",
    });

    const link = await screen.findByRole("button", { name: "src/app/main.ts" });
    link.click();
    expect(openFile).toHaveBeenCalledWith("src/app/main.ts");
    // No existence check needed when the path is already a known change.
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not treat non-path inline code as a file (no spurious fetch)", async () => {
    // `git status` has whitespace and no directory segment → fails the
    // path-shape heuristic, so no existence request is made and it stays code.
    const openFile = vi.fn();
    renderMessage("Run `git status` to check.", {
      openFile,
      isChangedPath: () => false,
      conversationId: "conv_1",
    });

    const span = await screen.findByText("git status");
    expect(span.tagName).toBe("CODE");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("linkifies a '~'-relative path under the workspace root, opening the relative path", async () => {
    // The reported bug: the agent writes `~/ws/foo.md` while the working dir
    // is `~/ws`. With home + root known, this resolves to the root-level file
    // `foo.md` — a bare basename the path-shape heuristic alone would reject.
    // Existence is checked by listing the workspace ROOT (bare /filesystem).
    // Root-level entries carry bare-basename paths (no parent prefix).
    fetchMock.mockResolvedValue(rootListingResponse(["foo.md"]));
    const openFile = vi.fn();
    renderMessage("I wrote `~/ws/foo.md` for you.", {
      openFile,
      isChangedPath: () => false,
      conversationId: "conv_1",
      workspaceRoot: "/home/u/ws",
      workspaceHome: "/home/u",
    });

    // The span shows the original `~/ws/foo.md` text but links to the resolved
    // workspace-relative `foo.md` — failure means tilde-expand/strip-root or
    // the root-level existence check broke.
    const link = await screen.findByRole("button", { name: "~/ws/foo.md" });
    link.click();
    expect(openFile).toHaveBeenCalledWith("foo.md");
    // Parent of a root-level file is the workspace root → bare /filesystem,
    // not /filesystem/<dir>.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toContain("/environments/default/filesystem?");
  });

  it("linkifies an absolute path under the workspace root", async () => {
    // Absolute paths were rejected outright before; now an absolute path under
    // the root strips to its relative form and links.
    fetchMock.mockResolvedValue(dirListingResponse("src", ["app.ts"]));
    const openFile = vi.fn();
    renderMessage("See `/home/u/ws/src/app.ts`.", {
      openFile,
      isChangedPath: () => false,
      conversationId: "conv_1",
      workspaceRoot: "/home/u/ws",
      workspaceHome: "/home/u",
    });

    const link = await screen.findByRole("button", { name: "/home/u/ws/src/app.ts" });
    link.click();
    expect(openFile).toHaveBeenCalledWith("src/app.ts");
    expect(fetchMock.mock.calls[0][0]).toContain("/filesystem/src?");
  });

  it("linkifies an absolute path OUTSIDE the workspace root via a base=host listing", async () => {
    // `/etc/hosts` is absolute and not under the root. Previously that was
    // unresolvable dead text; now it stays host-absolute, its ABSOLUTE parent
    // is listed via base=host (the files panel's browse-anywhere plumbing —
    // entries echo names relative to the listed dir, same wire shape as a
    // root listing), and a confirmed file linkifies and opens host-absolute.
    fetchMock.mockResolvedValue(rootListingResponse(["hosts"]));
    const openFile = vi.fn();
    renderMessage("Check `/etc/hosts` on the box.", {
      openFile,
      isChangedPath: () => false,
      conversationId: "conv_1",
      workspaceRoot: "/home/u/ws",
      workspaceHome: "/home/u",
    });

    const link = await screen.findByRole("button", { name: "/etc/hosts" });
    link.click();
    expect(openFile).toHaveBeenCalledWith("/etc/hosts");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("/filesystem/etc?");
    expect(url).toContain("base=host");
  });
});

describe("BlockRenderer pull request references", () => {
  beforeEach(() => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("links references in assistant text but not in tool output", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["github-info", "conv_1"], {
      object: "session.github.info",
      available: true,
      repo: { name_with_owner: "acme/app", host: "github.com" },
      workspace_repo: { name_with_owner: "acme/app", host: "github.com" },
      // The session links both numbers, so only the surface decides whether one links.
      prs: [
        { url: "https://github.com/acme/app/pull/4242", host: "github.com", number: 4242 },
        { url: "https://github.com/acme/app/pull/5551234", host: "github.com", number: 5551234 },
      ],
    });
    // A description field renders as Markdown prose, the same renderer as assistant text.
    const output = JSON.stringify({
      description: "Merged in #5551234 after **review**.\n\nThen deployed.",
    });
    const items: RenderItem[] = [
      { kind: "text", itemId: "t1", text: "Landed in #4242.", final: true },
      {
        kind: "tool",
        itemId: "fc_1",
        execution: {
          name: "read_file",
          arguments: {},
          argsSummary: "",
          callId: "call_1",
          agentName: "test",
          executedBy: "server",
          output,
        },
        output,
        state: "output-available",
        startedAt: null,
        duration: undefined,
      },
    ];
    render(
      <TestProviders
        queryClient={qc}
        fileViewerContext={{ ...FILE_VIEWER_NOOP, conversationId: "conv_1" }}
      >
        <BlockRenderer items={items} sessionStatus="running" />
      </TestProviders>,
    );

    expect(await screen.findByRole("link", { name: /#4242/ })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/4242",
    );
    fireEvent.click(screen.getByRole("button", { name: "Read 1 file" }));
    fireEvent.click(screen.getByText("Read file"));
    const prose = await screen.findByTestId("tool-prose-value");
    expect(await within(prose).findByText("review")).toBeVisible();
    expect(prose).toHaveTextContent("Merged in #5551234");
    expect(within(prose).queryByRole("link")).not.toBeInTheDocument();
  });
});
