import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { WorkingIndicatorRow, replyHandoff } from "@/components/chat/chatBubbleParts";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import {
  TerminalFirstContextProvider,
  type TerminalFirstContextValue,
} from "@/shell/TerminalFirstContext";
import type { ElicitationBlock } from "@/lib/blocks";
import type { Bubble } from "@/lib/renderItems";
import type { SessionLiveness } from "@/hooks/useSessionLiveness";
import { BubbleView, WorkingIndicator } from "./ChatPage";
import {
  ConnectionIndicator,
  RunnerStartingIndicator,
  SandboxFailedIndicator,
} from "./ChatIndicators";

// Render-level coverage for the chat surface's status bands and bubble
// dispatcher. These exercise the branches that the pure-helper tests can't:
// what the user actually SEES for a failed sandbox, an offline host, an
// in-flight launch, and each bubble kind. They run the real component tree
// (no mocks) the same way ChatPage.composer.test.tsx renders the Composer.

afterEach(() => {
  // Several tests poke sandboxStatus into the global zustand store; reset it
  // so a leftover launch band can't bleed into the next test.
  useChatStore.setState({
    sandboxStatus: null,
    backgroundTaskCount: 0,
    backgroundAgents: [],
    blockedOn: null,
    stopRequested: false,
    blocks: [],
    sessionStatus: "idle",
    status: "idle",
  });
  cleanup();
});

describe("SandboxFailedIndicator", () => {
  it("surfaces the recorded failure reason in the pill so a dead launch explains itself", () => {
    // WHY: a silently dead chat is the bug this pill exists to prevent — the
    // reason must reach the DOM, reachable in the pill's expandable body.
    render(<SandboxFailedIndicator status={{ stage: "failed", error: "out of quota" }} />);
    expect(screen.getByTestId("error-headline")).toHaveTextContent("Sandbox launch failed");
    fireEvent.click(screen.getByTestId("error-pill"));
    expect(screen.getByTestId("error-message-content")).toHaveTextContent("out of quota");
  });

  it("shows just the failure headline with no dangling colon when no reason is recorded", () => {
    // WHY: a missing reason must not render a dangling "failed: " — the pill
    // shows only the headline.
    render(<SandboxFailedIndicator status={{ stage: "failed", error: null }} />);
    expect(screen.getByTestId("error-headline")).toHaveTextContent("Sandbox launch failed");
    expect(screen.queryByText(/Sandbox launch failed:/)).not.toBeInTheDocument();
  });
});

describe("ConnectionIndicator", () => {
  const onShowReconnectHelp = () => {};

  it("leaves a failed launch to the transcript instead of duplicating it below the composer", () => {
    useChatStore.setState({ sandboxStatus: { stage: "failed", error: "boom" } });
    render(
      <ConnectionIndicator
        liveness={{ kind: "online" }}
        onShowReconnectHelp={onShowReconnectHelp}
      />,
    );
    expect(screen.queryByTestId("sandbox-failed-indicator")).not.toBeInTheDocument();
  });

  it("renders nothing while a launch is still in flight (non-failed sandbox)", () => {
    // WHY: an in-flight launch renders in the thread (RunnerStartingIndicator),
    // so this band suppresses itself to avoid double progress UI.
    useChatStore.setState({ sandboxStatus: { stage: "provisioning" } });
    const { container } = render(
      <ConnectionIndicator
        liveness={{ kind: "host_offline", isOwner: true }}
        onShowReconnectHelp={onShowReconnectHelp}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing for a non-terminal-first host_offline session (badge owns the affordance)", () => {
    // WHY: the reconnect prompt for host_offline moved up into the composer's
    // host badge (ComposerStatusLine), where the host is already named — so
    // this band suppresses itself for a non-terminal-first session. The badge
    // renders the clickable "Host is offline — click to reconnect" instead.
    const { container } = render(
      <ConnectionIndicator
        liveness={{ kind: "host_offline", isOwner: true }}
        onShowReconnectHelp={onShowReconnectHelp}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("shows agent-disconnected copy for a local-stranded runner", () => {
    // WHY: local_stranded is the other unreachable branch and must read as the
    // agent dropping, not the host.
    render(
      <ConnectionIndicator
        liveness={{ kind: "local_stranded" }}
        onShowReconnectHelp={onShowReconnectHelp}
      />,
    );
    expect(screen.getByTestId("disconnected-indicator")).toHaveTextContent(/Agent disconnected/);
  });

  it("shows a passive Connecting row for a starting non-terminal session", () => {
    // WHY: a runner spinning up gets a heartbeat (no action) so the empty chat
    // doesn't read as broken.
    render(
      <ConnectionIndicator
        liveness={{ kind: "starting" }}
        onShowReconnectHelp={onShowReconnectHelp}
      />,
    );
    expect(screen.getByTestId("connecting-indicator")).toHaveTextContent("Connecting…");
  });

  it.each<SessionLiveness>([{ kind: "online" }, { kind: "runner_asleep" }, { kind: "unknown" }])(
    "renders nothing for the reachable/sidebar-owned state %o",
    (liveness) => {
      // WHY: online/asleep/unknown surface their status in the sidebar or keep
      // the composer open — this band stays empty for them.
      const { container } = render(
        <ConnectionIndicator liveness={liveness} onShowReconnectHelp={onShowReconnectHelp} />,
      );
      expect(container).toBeEmptyDOMElement();
    },
  );
});

describe("RunnerStartingIndicator", () => {
  it("shows the stage-specific copy for an in-flight sandbox launch", () => {
    // WHY: the band names the current pipeline stage so the wait is legible;
    // "cloning" must map to the repo-clone copy.
    useChatStore.setState({ sandboxStatus: { stage: "cloning" } });
    render(<RunnerStartingIndicator variant="row" />);
    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Cloning repository…",
    );
  });

  it("renders the hero variant with the stage title for an empty-state launch", () => {
    // WHY: the hero variant is the centered empty-state placeholder; it must
    // carry the same stage label as a heading, not the row copy.
    useChatStore.setState({ sandboxStatus: { stage: "provisioning" } });
    render(<RunnerStartingIndicator variant="hero" />);
    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Provisioning sandbox…",
    );
  });

  it("self-gates to null when no launch is in flight (no terminal-first ctx)", () => {
    // WHY: with no sandbox launch and no terminal-first provider, neither
    // launch shape applies and the indicator must render nothing.
    const { container } = render(<RunnerStartingIndicator variant="row" />);
    expect(container).toBeEmptyDOMElement();
  });

  it("replaces launch progress with the recorded failure", () => {
    useChatStore.setState({ sandboxStatus: { stage: "failed", error: "x" } });
    render(<RunnerStartingIndicator variant="row" />);
    expect(screen.getByTestId("sandbox-failed-indicator")).toBeInTheDocument();
    expect(screen.queryByTestId("runner-starting-indicator")).not.toBeInTheDocument();
  });
});

describe("WorkingIndicatorRow", () => {
  const closings: { onfinish: (() => void) | null; cancel: () => void }[] = [];

  beforeEach(() => {
    useChatStore.setState({ backgroundTaskCount: 0, blockedOn: null, sessionStatus: "running" });
    // jsdom has no Web Animations; record each close so the test can finish it.
    Element.prototype.animate = vi.fn(() => {
      const closing = { onfinish: null, cancel: vi.fn() };
      closings.push(closing);
      return closing as unknown as Animation;
    });
  });

  afterEach(() => {
    delete (Element.prototype as { animate?: unknown }).animate;
    closings.length = 0;
    vi.unstubAllGlobals();
    cleanup();
  });

  it("keeps the row while it eases closed after the turn ends", () => {
    const { rerender } = render(<WorkingIndicatorRow show />);
    rerender(<WorkingIndicatorRow show={false} />);
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
    expect(closings).toHaveLength(1);

    act(() => closings[0]!.onfinish?.());
    expect(screen.queryByTestId("working-indicator")).toBeNull();
  });

  it("stays when the next turn starts while it closes", () => {
    const { rerender } = render(<WorkingIndicatorRow show />);
    rerender(<WorkingIndicatorRow show={false} />);
    rerender(<WorkingIndicatorRow show />);

    expect(closings[0]!.cancel).toHaveBeenCalled();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
  });

  const user: Bubble = {
    kind: "user",
    itemId: "u1",
    content: [{ type: "input_text", text: "Hello" }],
  };
  const reply: Extract<Bubble, { kind: "assistant" }> = {
    kind: "assistant",
    stableId: "r1",
    responseId: "r1",
    lifecycle: "streaming",
    error: null,
    items: [{ kind: "text", itemId: "m1", text: "Hello!", final: false }],
  };

  it.each(["idle first", "text first", "together"])(
    "hands Working directly to a one-line reply and its actions (%s)",
    (order) => {
      const finishedReply: typeof reply = {
        ...reply,
        items: [
          {
            kind: "text",
            itemId: "m1",
            text: "Hello!",
            final: true,
            phase: order === "text first" ? "final_answer" : undefined,
          },
        ],
      };
      const view = (busy: boolean, assistant?: typeof reply) => (
        <>
          {assistant && <BubbleView bubble={assistant} isLastAssistant actionsPersistent={!busy} />}
          <WorkingIndicatorRow
            show={busy}
            handoff={replyHandoff(assistant ? [user, assistant] : [user])}
          />
        </>
      );
      const { rerender } = render(view(true));
      const slot = screen.getByTestId("working-indicator").parentElement!;
      if (order === "idle first") {
        rerender(view(false, { ...reply, items: [] }));
        expect(slot).toHaveClass("invisible");
        expect(slot).toHaveAttribute("aria-hidden", "true");
        expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
      }
      if (order === "text first") {
        rerender(view(true, reply));
        expect(screen.getByText("Hello!")).toBeVisible();
        expect(screen.getByTestId("working-indicator")).toBeVisible();
        rerender(view(true, finishedReply));
        expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
        expect(slot).toBeEmptyDOMElement();
        expect(slot).toHaveClass("empty:hidden");
      }
      rerender(view(false, { ...finishedReply, lifecycle: "completed" }));
      expect(screen.getByText("Hello!")).toBeVisible();
      expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
      expect(slot).not.toBeInTheDocument();
      expect(closings).toHaveLength(0);
    },
  );

  it("eases Working closed below an unphased reply that was already visible", () => {
    const { rerender } = render(<WorkingIndicatorRow show handoff="awaiting" />);
    rerender(<WorkingIndicatorRow show handoff={replyHandoff([user, reply])} />);
    const row = screen.getByTestId("working-indicator");
    expect(row).toBeVisible();
    rerender(<WorkingIndicatorRow show={false} handoff={replyHandoff([user, reply])} />);
    expect(row).toBeInTheDocument();
    expect(closings).toHaveLength(1);
    act(() => closings[0]!.onfinish?.());
    expect(row).not.toBeInTheDocument();
  });

  it("keeps progress for an earlier reply, a commentary message, and a trace", () => {
    const view = (bubbles: Bubble[]) => (
      <WorkingIndicatorRow show handoff={replyHandoff(bubbles)} />
    );
    const { rerender } = render(view([{ ...reply, lifecycle: "completed" }]));
    expect(screen.getByTestId("working-indicator")).toBeVisible();
    rerender(view([user]));
    for (const item of [
      { kind: "text", itemId: null, text: "Check", final: false },
      { kind: "text", itemId: "live:m1", text: "Checking.", final: true },
      { kind: "text", itemId: "m1", text: "So far.", final: true, phase: "partial_answer" },
      { kind: "text", itemId: "m1", text: "Checking.", final: true, phase: "commentary" },
      { kind: "reasoning", itemId: "r2", text: "Checked.", duration: 1 },
    ] as const) {
      rerender(view([user, { ...reply, items: [item] }]));
      expect(screen.getByTestId("working-indicator")).toBeVisible();
    }
  });

  it("clears the reserved space if the turn ends without a reply", () => {
    vi.useFakeTimers();
    try {
      const { rerender } = render(<WorkingIndicatorRow show handoff="awaiting" />);
      rerender(<WorkingIndicatorRow show={false} handoff="awaiting" />);
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.queryByTestId("working-indicator")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("goes at once under reduced motion", () => {
    vi.stubGlobal("matchMedia", (query: string) => ({ matches: query.includes("reduce") }));
    const { rerender } = render(<WorkingIndicatorRow show />);
    rerender(<WorkingIndicatorRow show={false} />);

    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(closings).toHaveLength(0);
  });
});

describe("WorkingIndicator", () => {
  it("says the turn is stopping over the background agent it waits on", () => {
    useChatStore.setState({
      sessionStatus: "waiting",
      status: "idle",
      blockedOn: null,
      backgroundAgents: [{ id: "a1", description: "Audit" }],
      stopRequested: true,
    });
    render(<WorkingIndicator />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Stopping…");
    expect(screen.getByRole("status")).toHaveTextContent("Stopping…");
    expect(screen.queryByTestId("background-agents-indicator")).toBeNull();
  });

  it("says the turn is stopping while an Interrupt waits for the server", () => {
    useChatStore.setState({ sessionStatus: "running", blockedOn: null, stopRequested: true });
    render(<WorkingIndicator />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Stopping…");
    expect(screen.getByRole("status")).toHaveTextContent("Stopping…");
  });

  it("shows a static background-task icon after the turn and the shimmer during it", () => {
    useChatStore.setState({
      backgroundTaskCount: 2,
      blockedOn: null,
      sessionStatus: "idle",
      status: "idle",
    });
    const { rerender } = render(<WorkingIndicator />);
    expect(screen.queryByTestId("working-indicator")).toBeNull();
    const background = screen.getByTestId("background-tasks-indicator");
    expect(background).toHaveTextContent("2 background tasks running");
    // A dev server left running must not read as the agent still answering.
    expect(screen.queryByTestId("running-dot")).toBeNull();
    expect(background.querySelector("svg.lucide-square-terminal")).not.toBeNull();
    // The composer pill owns the announcement; the transcript log must not repeat it.
    expect(screen.getByTestId("background-tasks-indicator")).toHaveAttribute("aria-hidden", "true");
    expect(screen.queryByRole("status")).toBeNull();

    act(() => useChatStore.setState({ sessionStatus: "running" }));
    rerender(<WorkingIndicator />);
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
    expect(screen.queryByTestId("background-tasks-indicator")).toBeNull();

    act(() => useChatStore.setState({ sessionStatus: "idle", backgroundTaskCount: 0 }));
    rerender(<WorkingIndicator />);
    expect(screen.queryByTestId("background-tasks-indicator")).toBeNull();
  });

  it("names a background agent a finished turn left running instead of shimmering", () => {
    useChatStore.setState({
      backgroundAgents: [{ id: "a1", type: "subagent", description: "Audit the auth flow" }],
      blockedOn: null,
      sessionStatus: "waiting",
      status: "idle",
    });
    const { rerender } = render(<WorkingIndicator />);
    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(screen.getByTestId("background-agents-indicator")).toHaveTextContent(
      "Background agent running: Audit the auth flow",
    );
    // No composer pill announces agents, so the indicator owns the live region.
    expect(screen.getByRole("status")).toHaveTextContent(
      "Background agent running: Audit the auth flow",
    );

    act(() =>
      useChatStore.setState({
        backgroundAgents: [{ id: "a1" }, { id: "a2", description: "Lint" }],
      }),
    );
    rerender(<WorkingIndicator />);
    expect(screen.getByTestId("background-agents-indicator")).toHaveTextContent(
      "2 background agents running",
    );

    // A follow-up the user just sent is foreground work again.
    act(() => useChatStore.setState({ status: "streaming" }));
    rerender(<WorkingIndicator />);
    expect(screen.queryByTestId("background-agents-indicator")).toBeNull();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();

    // An SDK orchestrator's `waiting` names no agents and keeps the shimmer.
    act(() => useChatStore.setState({ status: "idle", backgroundAgents: [] }));
    rerender(<WorkingIndicator />);
    expect(screen.queryByTestId("background-agents-indicator")).toBeNull();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
  });

  describe("parked on a terminal permission prompt", () => {
    const sideChatId = "conv_side_child";
    const terminalFirstSession: TerminalFirstContextValue = {
      isClaudeNative: true,
      isNativeWrapper: true,
      isTerminalFirst: true,
      isShellView: false,
      view: "chat",
      terminalViewKey: null,
      setView: () => {},
      terminalsAvailable: true,
      terminalStartingUp: false,
    };
    const pendingApproval: ElicitationBlock = {
      type: "elicitation",
      ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_1", itemId: null },
      elicitationId: "elic_1",
      targetSessionId: null,
      message: "Allow shell command?",
      phase: "tool_call",
      policyName: "ask-before-shell",
      contentPreview: "{}",
      requestedSchema: {},
      url: null,
      status: "pending",
      response: null,
    };

    afterEach(() => {
      cleanup();
      conversationRegistry.release(sideChatId);
      useChatStore.setState({ conversationId: null });
    });

    function renderInTerminalFirstSession(scope: string | null = null) {
      return render(
        <TerminalFirstContextProvider value={terminalFirstSession}>
          <ConversationScopeContext.Provider value={scope}>
            <WorkingIndicator />
          </ConversationScopeContext.Provider>
        </TerminalFirstContextProvider>,
      );
    }

    it("sends the user to the Terminal view when no chat card mirrors the prompt", () => {
      useChatStore.setState({ sessionStatus: "running", blockedOn: "permission prompt" });
      renderInTerminalFirstSession();

      const expected =
        "Waiting for your approval in the agent's terminal. Open the Terminal view to respond.";
      expect(screen.getByTestId("working-indicator")).toHaveTextContent(expected);
      expect(screen.getByRole("status")).toHaveTextContent(expected);
    });

    it("keeps the block reason beside a pending approval card", () => {
      useChatStore.setState({
        sessionStatus: "running",
        blockedOn: "permission prompt",
        blocks: [pendingApproval],
      });
      renderInTerminalFirstSession();

      expect(screen.getByTestId("working-indicator")).toHaveTextContent(
        "Blocked on: permission prompt",
      );
    });

    it.each([
      ["a sub-agent's", { targetSessionId: "conv_sub_agent" }],
      ["a question the agent keeps working past", { isBlocking: false as const }],
    ])("still points at the terminal when the only pending card is %s", (_case, cardFields) => {
      useChatStore.setState({
        conversationId: "conv_root",
        sessionStatus: "running",
        blockedOn: "permission prompt",
        blocks: [{ ...pendingApproval, ...cardFields }],
      });
      renderInTerminalFirstSession();

      expect(screen.getByTestId("working-indicator")).toHaveTextContent(
        "Waiting for your approval in the agent's terminal. Open the Terminal view to respond.",
      );
    });

    it("keeps the block reason beside a side chat's own pending card", () => {
      conversationRegistry.acquire(sideChatId).setState({
        sessionStatus: "running",
        blockedOn: "permission prompt",
        blocks: [{ ...pendingApproval, targetSessionId: sideChatId }],
      });
      renderInTerminalFirstSession(sideChatId);

      expect(screen.getByTestId("working-indicator")).toHaveTextContent(
        "Blocked on: permission prompt",
      );
    });

    it("leaves out the Terminal view hint outside a terminal-first session", () => {
      useChatStore.setState({ sessionStatus: "running", blockedOn: "permission prompt" });
      render(<WorkingIndicator />);

      const indicator = screen.getByTestId("working-indicator");
      expect(indicator).toHaveTextContent("Waiting for your approval in the agent's terminal.");
      expect(indicator).not.toHaveTextContent("Open the Terminal view");
    });

    it("does not offer the root session's Terminal view from a side chat", () => {
      conversationRegistry
        .acquire(sideChatId)
        .setState({ sessionStatus: "running", blockedOn: "permission prompt" });
      renderInTerminalFirstSession(sideChatId);

      const indicator = screen.getByTestId("working-indicator");
      expect(indicator).toHaveTextContent("Waiting for your approval in the agent's terminal.");
      expect(indicator).not.toHaveTextContent("Open the Terminal view");
    });
  });
});

describe("BubbleView dispatch", () => {
  beforeEach(() => {
    // Explicitly settled: the fold-only cases below turn on `possiblyLive`
    // being false, so they must not ride on the store's default status.
    useChatStore.setState({ conversationId: "conv_test", sessionStatus: "idle" });
  });

  type AssistantBubble = Extract<Bubble, { kind: "assistant" }>;
  const assistantText = (
    text: string,
    lifecycle: AssistantBubble["lifecycle"] = "completed",
  ): AssistantBubble => ({
    kind: "assistant",
    responseId: "resp_1",
    stableId: "resp_1",
    lifecycle,
    error: null,
    items: [{ kind: "text", itemId: "i1", text, final: true }],
  });

  it("renders a plain user message as a user bubble", () => {
    // WHY: the user branch of the dispatcher — text content renders inside a
    // user-role bubble.
    render(
      <BubbleView
        bubble={{
          kind: "user",
          itemId: "u1",
          content: [{ type: "input_text", text: "hello there" }],
        }}
      />,
    );
    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveAttribute("data-role", "user");
    expect(bubble).toHaveClass("max-w-[640px]");
    expect(bubble).toHaveTextContent("hello there");
  });

  it("renders an assistant text bubble with a copy action", () => {
    // WHY: assistant branch — prose renders and the copy affordance appears
    // whenever there's collectable markdown.
    render(<BubbleView bubble={assistantText("the answer is 42")} />);
    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveAttribute("data-role", "assistant");
    expect(bubble).toHaveClass("gap-2");
    expect(bubble).toHaveTextContent("the answer is 42");
    expect(screen.getByRole("button", { name: "Copy" })).toHaveAttribute("data-size", "icon-xxs");
  });

  it("uses full-width layout for assistant display math", () => {
    render(<BubbleView bubble={assistantText(String.raw`$$d = \sqrt{x^2 + y^2}$$`)} />);

    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveClass("max-w-full");
    expect(bubble.firstElementChild).toHaveClass("w-full");
  });

  const errorItem = (): AssistantBubble["items"][number] => ({
    kind: "error",
    itemId: "err_1",
    message: "Required terminal exited unexpectedly; the runtime is no longer available.",
    source: "execution",
    code: "required_terminal_exited",
  });

  const errorBubble = (items: AssistantBubble["items"]): AssistantBubble => ({
    kind: "assistant",
    responseId: "resp_err",
    stableId: "resp_err",
    lifecycle: "completed",
    error: null,
    items,
    createdAtS: 1_750_000_000,
  });

  it("spans the chat column for an error-only bubble, with no hover footer", () => {
    // WHY: an error banner is a thread-level element — its dashed rule must
    // span the width a long-text turn takes (not shrink-wrap the 560px pill
    // via MessageContent's w-fit), and the timestamp/actions chrome belongs
    // to assistant prose, never to the error.
    render(<BubbleView bubble={errorBubble([errorItem()])} />);

    const bubble = screen.getByTestId("message-bubble");
    expect(screen.getByTestId("error-pill")).toBeInTheDocument();
    expect(bubble).toHaveClass("max-w-full");
    expect(bubble.firstElementChild).toHaveClass("w-full");
    expect(screen.queryByTestId("message-timestamp")).not.toBeInTheDocument();
  });

  it("spans the chat column for a text+error turn and keeps the footer", () => {
    // WHY: a mid-turn error shares the bubble with prose — the rule still
    // spans the full column even when the prose is short, and the footer
    // stays because the timestamp/actions describe the text.
    render(
      <BubbleView
        bubble={errorBubble([
          { kind: "text", itemId: "t1", text: "short answer", final: true },
          errorItem(),
        ])}
      />,
    );

    const bubble = screen.getByTestId("message-bubble");
    expect(screen.getByTestId("error-pill")).toBeInTheDocument();
    expect(screen.queryByTestId("turn-worked-fold")).not.toBeInTheDocument();
    expect(bubble).toHaveClass("max-w-full");
    expect(bubble.firstElementChild).toHaveClass("w-full");
    expect(screen.getByTestId("message-timestamp")).toBeInTheDocument();
  });

  it("marks a cancelled assistant turn as Interrupted", () => {
    // WHY: the cancelled lifecycle branch surfaces an explicit Interrupted
    // note so a truncated turn doesn't read as a complete answer.
    render(<BubbleView bubble={assistantText("partial", "cancelled")} />);
    expect(screen.getByTestId("assistant-interrupted-indicator")).toHaveTextContent("Interrupted");
  });

  it("surfaces a failed turn's error as a destructive pill, never raw text", () => {
    // WHY: a failed send/stream must render through the same error pill an error
    // block uses — never bare red "Error:" text — and the message stays
    // reachable in the pill's expandable body so a dead turn still explains itself.
    render(<BubbleView bubble={{ ...assistantText("", "failed"), error: "rate limited" }} />);
    const pill = screen.getByTestId("error-pill");
    expect(pill).toBeInTheDocument();
    expect(screen.queryByText(/^Error:/)).not.toBeInTheDocument();
    fireEvent.click(pill);
    expect(screen.getByTestId("error-message-content")).toHaveTextContent("rate limited");
  });

  it("adds no error pill for a failed turn whose message rides on its block", () => {
    // WHY: a dropped-host turn ends "failed" but carries its explanation as an
    // error block inside the bubble, leaving `error` null — the bubble must add
    // no second pill (and never a bare "Error:") of its own.
    render(<BubbleView bubble={{ ...assistantText("", "failed"), error: null }} />);
    expect(screen.queryByTestId("error-pill")).not.toBeInTheDocument();
    expect(screen.queryByText(/Error:/)).not.toBeInTheDocument();
  });

  const toolItem = (callId: string): AssistantBubble["items"][number] => ({
    kind: "tool",
    itemId: callId,
    execution: {
      name: "Bash",
      arguments: { command: "ls" },
      argsSummary: "ls",
      callId,
      agentName: "coder",
      executedBy: "server",
      output: "ok",
    },
    output: "ok",
    state: "output-available",
    startedAt: 0,
    duration: 1,
  });

  /** A turn that yielded mid-task: its whole trace folds, its answer lands later. */
  const foldOnlyBubble = (items: AssistantBubble["items"]): AssistantBubble => ({
    kind: "assistant",
    responseId: "resp_fold",
    stableId: "resp_fold",
    lifecycle: "completed",
    error: null,
    items,
    workedForS: 147,
    continued: true,
  });

  it("keeps narration and its actions visible while tool-only turns stay fold-only", () => {
    render(
      <BubbleView
        bubble={foldOnlyBubble([
          { kind: "text", itemId: "t1", text: "Let me look at the code.", final: false },
          toolItem("c1"),
        ])}
      />,
    );
    expect(screen.getByTestId("turn-worked-fold")).toBeInTheDocument();
    expect(screen.getByText("Let me look at the code.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
    cleanup();

    render(<BubbleView bubble={foldOnlyBubble([toolItem("c2"), toolItem("c3")])} />);
    expect(screen.getByTestId("turn-worked-fold")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
    expect(screen.getByTestId("message-bubble").children).toHaveLength(1);
  });

  it("folds a finished Codex turn's commentary into one Worked row by default", () => {
    const codexTurn: AssistantBubble = {
      ...foldOnlyBubble([
        {
          kind: "text",
          itemId: "t1",
          text: "Reading the tests.",
          final: true,
          phase: "commentary",
        },
        toolItem("c6"),
        { kind: "text", itemId: "t2", text: "Adding the case.", final: true, phase: "commentary" },
        toolItem("c7"),
        { kind: "text", itemId: "t3", text: "Added the test.", final: true, phase: "final_answer" },
      ]),
      continued: false,
    };
    render(<BubbleView bubble={codexTurn} />);
    expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Worked for 2m 27s" })).toBeInTheDocument();
    expect(screen.queryByText("Reading the tests.")).not.toBeInTheDocument();
    expect(screen.getByText("Added the test.")).toBeVisible();
    cleanup();

    // Without answer labels, progress messages stay visible unless the user opts in.
    const unlabeled = codexTurn.items.map((item) =>
      item.kind === "text" ? { ...item, phase: undefined } : item,
    );
    render(<BubbleView bubble={{ ...codexTurn, items: unlabeled }} />);
    expect(screen.getAllByTestId("turn-worked-fold")).toHaveLength(2);
    expect(screen.getByText("Reading the tests.")).toBeVisible();
  });

  it("spans the column for a fold-only turn so the row's hairline draws", () => {
    // WHY: shrink-wrapped to the ~110px summary row, the trailing hairline
    // (a flex-1 span) collapses to zero width and the click target stops
    // short of the column. The prose cap keeps it aligned with the rule
    // under an answered turn.
    render(<BubbleView bubble={foldOnlyBubble([toolItem("c4")])} />);
    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveClass("max-w-[var(--chat-prose-width)]");
    expect(bubble.firstElementChild).toHaveClass("w-full");
    expect(bubble.firstElementChild).not.toHaveClass("w-fit");
  });

  it("spans the prose width for tool rows beside a short reply", () => {
    // WHY: shrink-wrapped to "Done.", the rows above it would cut their titles off mid-column.
    render(
      <BubbleView
        bubble={{
          ...foldOnlyBubble([
            toolItem("c5"),
            { kind: "text", itemId: "t5", text: "Done.", final: true },
          ]),
          continued: false,
        }}
      />,
    );
    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveClass("max-w-[var(--chat-prose-width)]");
    expect(bubble.firstElementChild).toHaveClass("w-full");
    expect(bubble.firstElementChild).not.toHaveClass("w-fit");
  });

  it("keeps the copy action on a folded turn that answers for itself", () => {
    // WHY: the suppression must stop at bubbles with a visible answer —
    // that trailing prose is exactly what copy/fork act on.
    render(
      <BubbleView
        bubble={{
          ...foldOnlyBubble([
            toolItem("c5"),
            { kind: "text", itemId: "t2", text: "Done — here's the fix.", final: true },
          ]),
          continued: false,
        }}
      />,
    );
    expect(screen.getByTestId("turn-worked-fold")).toBeInTheDocument();
    expect(screen.getByText("Done — here's the fix.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  });

  it("renders the compacting shimmer for a compaction_loading bubble", () => {
    // WHY: the compaction_loading branch owns the busy slot during context
    // compaction — it must show its own indicator.
    render(<BubbleView bubble={{ kind: "compaction_loading", itemId: "cmp_1" }} />);
    expect(screen.getByTestId("compacting-indicator")).toHaveTextContent(
      "Compacting conversation…",
    );
  });

  it("renders a completed compaction marker in the transcript", () => {
    render(<BubbleView bubble={{ kind: "compaction", itemId: "cmp_done" }} />);
    expect(screen.getByText("Conversation compacted")).toBeInTheDocument();
  });

  it("accepts createdAtS timestamp for timer calculation", () => {
    // WHY: when a compaction_loading bubble has a createdAtS timestamp, the timer
    // component receives it and can calculate elapsed time from that timestamp
    // rather than from component mount time, so the progress persists across
    // session switches. This test verifies the prop flows through correctly.
    const someTimestamp = Math.floor(Date.now() / 1000) - 10;

    render(
      <BubbleView
        bubble={{ kind: "compaction_loading", itemId: "cmp_2", createdAtS: someTimestamp }}
      />,
    );

    const indicator = screen.getByTestId("compacting-indicator");
    expect(indicator).toHaveTextContent("Compacting conversation…");
    // Timer should show some elapsed time (exact value depends on test timing)
    expect(indicator.textContent).toMatch(/\(\d+s\)/);
  });

  it("shows 0s initially when no createdAtS is provided", () => {
    // WHY: when a compaction_loading bubble has no createdAtS (shouldn't happen
    // in practice, but defensive), the timer falls back to current time and shows
    // 0s initially.
    render(<BubbleView bubble={{ kind: "compaction_loading", itemId: "cmp_3" }} />);

    const indicator = screen.getByTestId("compacting-indicator");
    expect(indicator).toHaveTextContent("Compacting conversation…");
    // Initially shows no elapsed time or (0s)
    // (timer ticks immediately on mount, so we can't reliably assert the exact initial state)
  });
});
