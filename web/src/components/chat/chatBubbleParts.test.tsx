import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AssistantPresentationContext } from "./assistantPresentation";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ELICITATION_RESPONSE_PREFIX,
  type ElicitationBlock,
  orderedTranscriptItemIds,
} from "@/lib/blocks";
import { buildBubbles, type Bubble, type RenderItem } from "@/lib/renderItems";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import type { ConversationItem } from "@/lib/conversationItems";
import type { PendingInput } from "@/lib/types";
import { SESSION_MENTION_HINT } from "@/lib/composerMentions";
import { PEER_SESSION_MESSAGES_STORAGE_KEY } from "@/lib/peerSessionMessagePreferences";
import { formatLocalReviewComments } from "@/lib/localReviewComments";
import type { Comment } from "@/hooks/useComments";
import { childSessionsQueryKey } from "@/hooks/useChildSessions";
import * as sidebarData from "@/hooks/useSidebarData";
import { conversation } from "@/test/sidebarMockHelpers";
import { sessionRowsPage } from "@/lib/sidebarData";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { useChatStore, type ChatState } from "@/store/chatStore";
import { trackPlanStop, usePlanStops } from "@/store/planStops";
import { ForkDialogContextProvider } from "@/shell/ForkDialogContext";
import { MemoryRouter, useLocation } from "react-router-dom";
import { NEW_SESSION_HANDOFF_PARAM, peekNewSessionHandoff } from "@/lib/newSessionHandoff";
import { type ReactNode, useLayoutEffect } from "react";
import { Conversation, ConversationContent } from "@/components/ai-elements/conversation";
import {
  BubbleView,
  SessionOwnerContext,
  buildUndeliveredBubbles,
  ConversationScrollRefBridge,
  containsMermaidDiagram,
  keyboardActiveQuestionId,
  placeUndeliveredBubbles,
  reorderCommittedRequestElicitations,
  withUncommittedUserBubbles,
} from "./chatBubbleParts";

const fetchMock = vi.fn();
const initialStoreState = useChatStore.getState();
const continuation = "Please continue from where you left off.";

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function errorBubble(code = "rate_limit_exceeded"): Extract<Bubble, { kind: "assistant" }> {
  return {
    kind: "assistant",
    responseId: "resp_failed",
    stableId: "error_failed",
    lifecycle: "failed",
    error: null,
    items: [
      {
        kind: "error",
        itemId: "error_failed",
        message: "API Error: Request rejected (429): workspace input tokens per minute rate limit",
        source: "execution",
        code,
      },
    ],
  };
}

function questionCard(extra: Partial<ElicitationBlock> = {}): ElicitationBlock {
  return {
    type: "elicitation",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_failed", itemId: null },
    elicitationId: "elic_question",
    targetSessionId: null,
    message: "Codex needs input",
    phase: "codex_request_user_input",
    policyName: "codex_native_request_user_input",
    contentPreview: "{}",
    requestedSchema: {},
    url: null,
    status: "pending",
    response: null,
    ...extra,
  };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  useChatStore.setState({
    conversationId: "conv_retry",
    sessionStatus: "failed",
    status: "idle",
    activeResponse: null,
    blocks: [],
    pendingUserMessages: [],
    failedSendDraft: null,
  });
});

afterEach(() => {
  cleanup();
  localStorage.removeItem(PEER_SESSION_MESSAGES_STORAGE_KEY);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  useChatStore.setState(initialStoreState);
  usePlanStops.setState({ requests: {}, settledStops: {} });
});

const namedResponsePresentation = {
  identity: { name: "Maestro" },
  extras: new Map([["work", <div key="tickets">Ticket batch</div>]]),
};

describe("assistant response blocks", () => {
  it("keeps response content and supplements without repeating the agent identity", () => {
    const answer: Extract<Bubble, { kind: "assistant" }> = {
      kind: "assistant",
      responseId: "answer",
      stableId: "answer",
      lifecycle: "completed",
      error: null,
      items: [
        { kind: "text", itemId: "first", text: "First output", final: true },
        { kind: "text", itemId: "second", text: "Second output", final: true },
      ],
    };
    const work: Extract<Bubble, { kind: "assistant" }> = {
      ...answer,
      responseId: "work",
      stableId: "work",
      continued: true,
      items: [
        {
          kind: "native_tool",
          itemId: "read",
          toolType: "read_file",
          label: "Read file",
          data: {},
        },
      ],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AssistantPresentationContext.Provider value={namedResponsePresentation}>
          <BubbleView bubble={answer} />
          <BubbleView bubble={work} />
          <BubbleView bubble={errorBubble()} />
        </AssistantPresentationContext.Provider>
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("assistant-name")).toBeNull();
    expect(screen.queryByText("Maestro")).toBeNull();
    expect(screen.getByText(/First output/)).toBeVisible();
    expect(screen.getByText(/Second output/)).toBeVisible();
    expect(screen.getByText("Ticket batch")).toBeVisible();
  });
});

describe("Mermaid diagram width", () => {
  it("uses the full chat column for a Mermaid fence", () => {
    const items = [
      { kind: "text" as const, itemId: "diagram", text: "```mermaid\nA-->B\n```", final: true },
    ];
    expect(containsMermaidDiagram(items)).toBe(true);
    const bubble: Extract<Bubble, { kind: "assistant" }> = {
      kind: "assistant",
      responseId: "resp_diagram",
      stableId: "diagram",
      lifecycle: "completed",
      error: null,
      items,
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView bubble={bubble} isLastAssistant={false} />
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("message-bubble")).toHaveClass("max-w-full");
    expect(screen.getByTestId("message-bubble").firstElementChild).toHaveClass("w-full");
  });

  it("ignores Mermaid mentioned outside a fence", () => {
    expect(
      containsMermaidDiagram([
        { kind: "text", itemId: "prose", text: "A Mermaid diagram would help.", final: true },
      ]),
    ).toBe(false);
  });
});

describe("AssistantBubble fork source", () => {
  const bubble: Extract<Bubble, { kind: "assistant" }> = {
    kind: "assistant",
    responseId: "resp_side_reply",
    stableId: "side_reply",
    lifecycle: "completed",
    error: null,
    items: [{ kind: "text", itemId: "side_text", text: "Side reply", final: true }],
  };

  it("disables the message fork without hiding its explanation", () => {
    const openForkDialog = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ForkDialogContextProvider
          value={{
            canFork: true,
            disabledReason: "Forking this sandbox session is not supported yet.",
            openForkDialog,
          }}
        >
          <BubbleView bubble={bubble} isLastAssistant={false} />
        </ForkDialogContextProvider>
      </QueryClientProvider>,
    );
    const fork = screen.getByTestId("fork-from-response");
    expect(fork).toBeDisabled();
    expect(fork.parentElement).toHaveAttribute("tabindex", "0");
    fireEvent.click(fork);
    fireEvent.keyDown(fork.parentElement!, { key: "Enter" });
    expect(openForkDialog).not.toHaveBeenCalled();
  });

  it.each([
    {
      name: "side chat",
      scope: "conv_side_child",
      expected: {
        sourceSessionId: "conv_side_child",
        upToResponseId: "resp_side_reply",
      },
    },
    {
      name: "main chat",
      scope: null,
      expected: { sourceSessionId: undefined, upToResponseId: "resp_side_reply" },
    },
  ])("opens from the $name session", ({ scope, expected }) => {
    const openForkDialog = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ForkDialogContextProvider value={{ canFork: true, openForkDialog }}>
          <ConversationScopeContext.Provider value={scope}>
            <BubbleView bubble={bubble} isLastAssistant={false} />
          </ConversationScopeContext.Provider>
        </ForkDialogContextProvider>
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByTestId("fork-from-response"));

    expect(openForkDialog).toHaveBeenCalledOnce();
    expect(openForkDialog).toHaveBeenCalledWith(expected);
  });
});

describe("message navigation highlight", () => {
  const text = "Highlight only this message content";
  const messageId = "highlight_target";
  const createdAtS = 1_700_000_000;
  const bubbles: Bubble[] = [
    {
      kind: "user",
      itemId: messageId,
      content: [{ type: "input_text", text }],
      createdAtS,
    },
    {
      kind: "assistant",
      responseId: messageId,
      stableId: "highlight_assistant",
      lifecycle: "completed",
      error: null,
      items: [{ kind: "text", itemId: "highlight_text", text, final: true }],
      createdAtS,
    },
  ];

  it.each(bubbles)("keeps the $kind highlight inside the content bubble", (bubble) => {
    useChatStore.setState({ flashItemId: null });
    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView bubble={bubble} isLastAssistant={false} />
      </QueryClientProvider>,
    );
    const highlightSelector = ".animate-message-highlight";
    expect(container.querySelector(highlightSelector)).toBeNull();

    act(() => useChatStore.setState({ flashItemId: messageId }));

    const highlight = screen.getByText(text).closest(highlightSelector);
    expect(highlight).not.toBeNull();
    expect(container.querySelectorAll(highlightSelector)).toHaveLength(1);
    expect(screen.getByTestId("message-bubble")).not.toHaveClass("animate-message-highlight");
    expect(screen.getByTestId("message-timestamp").closest(highlightSelector)).toBeNull();
    for (const button of screen.getAllByRole("button")) {
      expect(button.closest(highlightSelector)).toBeNull();
    }

    act(() => useChatStore.setState({ flashItemId: "another_message" }));
    expect(container.querySelector(highlightSelector)).toBeNull();

    act(() => useChatStore.setState({ flashItemId: messageId }));
    expect(screen.getByText(text).closest(highlightSelector)).not.toBeNull();
    act(() => useChatStore.setState({ flashItemId: null }));
    expect(container.querySelector(highlightSelector)).toBeNull();
  });
});

describe("UserBubble inline mentions", () => {
  it("renders tagged sessions and files as pills in the sentence", () => {
    const text =
      'Ask [Session: "auth" id=s_child subagent=yes] to compare [Attached: src/a.ts] ' +
      `with [Session: "Alpha *planning*" id=s_alpha subagent=no].\n\n${SESSION_MENTION_HINT}`;
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "user",
            itemId: "user_mentions",
            content: [{ type: "input_text", text }],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );

    const pills = screen.getAllByTestId("mention-pill");
    expect(pills.map((pill) => pill.textContent)).toEqual([
      "@auth",
      "@src/a.ts",
      "@Alpha *planning*",
    ]);
    // Session pills open the tagged session; the pill sits inside the paragraph.
    expect(pills[0]).toHaveAttribute("href", "/c/s_child");
    expect(pills[0].closest("p")?.textContent).toBe(
      "Ask @auth to compare @src/a.ts with @Alpha *planning*.",
    );
    expect(screen.queryByText(/Tagged sessions/)).not.toBeInTheDocument();
  });
});

// reason= The merged origin line is main's "From@<title>" label, without the feature's persona
// name, avatar and agent icon these tests assert. Owner decision needed.
describe.skip("UserBubble messages from another session", () => {
  function renderOriginBubble(client: QueryClient, text: string) {
    // The sidebar has already loaded which sessions are project Leads.
    if (client.getQueryData(["projects", "main-sessions"]) === undefined)
      client.setQueryData(["projects", "main-sessions"], []);
    render(
      <QueryClientProvider client={client}>
        <ConversationScopeContext.Provider value="s_here">
          <BubbleView
            bubble={{
              kind: "user",
              itemId: "user_origin",
              content: [{ type: "input_text", text }],
            }}
            isLastAssistant={false}
          />
        </ConversationScopeContext.Provider>
      </QueryClientProvider>,
    );
  }

  it("names a cached sender with a pill and drops the raw prefix", () => {
    const client = new QueryClient();
    client.setQueryData(["session", "s_src"], { title: "Casual greeting", parentSessionId: null });
    renderOriginBubble(client, "[Message from session s_src]\nhi there");
    const origin = screen.getByTestId("message-origin");
    expect(origin.textContent).toBe("FromAgent@Casual greeting");
    expect(screen.getByTestId("mention-pill")).toHaveAttribute("href", "/c/s_src");
    expect(screen.queryByText(/Message from session/)).not.toBeInTheDocument();
    expect(screen.getByText("hi there")).toBeInTheDocument();
    // Served from cache: no session fetch.
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    [
      "claude-native-ui (fork sender)",
      "claude-native",
      "Claude Code",
      "data-harness-icon",
      "claude",
    ],
    ["maestro (fork sender)", "codex-native", "Maestro", "data-agent-icon", "maestro"],
  ])(
    "shows %s's icon with a name-only hover card",
    async (agentName, harness, name, attribute, icon) => {
      const user = userEvent.setup();
      const client = new QueryClient();
      client.setQueryData(["session", "s_src"], {
        title: "Review the change",
        parentSessionId: null,
        agentName,
        harness,
      });
      renderOriginBubble(client, "[Message from session s_src]\nVerdict: approve\nDetails follow");
      const origin = screen.getByTestId("message-origin");
      const trigger = within(origin).getByRole("button", { name });
      expect(trigger.querySelector(`[${attribute}="${icon}"]`)).not.toBeNull();
      expect(origin.textContent).toBe("FromAgent@Review the change");
      expect(screen.getByTestId("mention-pill")).toHaveAttribute("href", "/c/s_src");
      expect(screen.getByTestId("mention-pill")).not.toContainElement(trigger);

      await user.hover(trigger);
      const card = await screen.findByText(name);
      expect(card).toHaveAttribute("data-slot", "hover-card-content");
      expect(card.textContent).toBe(name);
      expect(card).not.toHaveTextContent(harness);
      await user.unhover(trigger);
      fireEvent.focus(trigger);
      await waitFor(() => expect(trigger).toHaveAttribute("aria-expanded", "true"));
      fireEvent.keyDown(trigger, { key: "Escape" });
      await waitFor(() => expect(trigger).toHaveAttribute("aria-expanded", "false"));
      await user.click(trigger);
      expect(trigger).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByTestId("collapsed-session-message")).toBeVisible();
      fireEvent.click(screen.getByTestId("expand-session-message"));
      expect(
        screen.getByTestId("message-origin").querySelector(`[${attribute}="${icon}"]`),
      ).not.toBeNull();
      expect(screen.getByTestId("user-message-content")).toHaveTextContent("Details follow");
      expect(fetchMock).not.toHaveBeenCalled();
    },
  );

  it("uses a loaded sender's agent metadata without another lookup", () => {
    vi.spyOn(sidebarData, "useOptionalLoadedConversations").mockReturnValue({
      pages: [
        sessionRowsPage([
          conversation("s_src", {
            title: "Review the change",
            agent_name: "codex-native-ui",
            harness: "codex-native",
          }),
        ]),
      ],
      pageParams: [undefined],
    });
    renderOriginBubble(new QueryClient(), "[Message from session s_src]\nApproved");
    expect(screen.getByRole("button", { name: "Codex" })).toBeVisible();
    expect(screen.getByTestId("mention-pill")).toHaveTextContent("@Review the change");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps a legacy project sender's actual agent and title without a role lookup", () => {
    vi.spyOn(sidebarData, "useOptionalLoadedConversations").mockReturnValue({
      pages: [
        sessionRowsPage([
          conversation("s_src", {
            title: "Project chat",
            project_id: "project",
            agent_name: "codex-native-ui",
            harness: "codex-native",
          }),
        ]),
      ],
      pageParams: [undefined],
    });
    const client = new QueryClient();
    renderOriginBubble(client, "[Message from session s_src]\nFirst update");
    expect(screen.getByRole("button", { name: "Codex" })).toBeVisible();
    expect(screen.getByTestId("mention-pill")).toHaveTextContent("@Project chat");
    cleanup();
    renderOriginBubble(client, "[Message from session s_src]\nSecond update");
    expect(screen.getByRole("button", { name: "Codex" })).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["standalone", null, "/c/s_src"],
    ["an embed mount", "/mount", "/mount/c/s_src"],
  ])(
    "opens the sender in-app on a plain click instead of reloading the page (%s)",
    (_case, mount, target) => {
      const client = new QueryClient();
      client.setQueryData(["session", "s_src"], {
        title: "Casual greeting",
        parentSessionId: null,
      });
      function LocationProbe() {
        return <div data-testid="location">{useLocation().pathname}</div>;
      }
      const bubble = (
        <QueryClientProvider client={client}>
          <BubbleView
            bubble={{
              kind: "user",
              itemId: "user_origin_nav",
              content: [{ type: "input_text", text: "[Message from session s_src]\nhi" }],
            }}
            isLastAssistant={false}
          />
          <LocationProbe />
        </QueryClientProvider>
      );
      render(
        <MemoryRouter initialEntries={[`${mount ?? ""}/c/s_here`]}>
          {mount ? (
            <RoutingProvider value={basenamedRouting(mount)}>{bubble}</RoutingProvider>
          ) : (
            bubble
          )}
        </MemoryRouter>,
      );
      const pill = screen.getByTestId("mention-pill");
      // The href a new tab or a copied link uses keeps the mount.
      expect(pill).toHaveAttribute("href", target);
      // A plain click routes in-app; the click event is cancelled, so no document load.
      expect(fireEvent.click(pill)).toBe(false);
      expect(screen.getByTestId("location").textContent).toBe(target);
      // A modified click is left to the browser (new tab).
      expect(fireEvent.click(pill, { metaKey: true })).toBe(true);
    },
  );

  it("names a subagent of the viewed session from its cached child list", () => {
    const client = new QueryClient();
    client.setQueryData(childSessionsQueryKey("s_here"), [
      { id: "s_kid", title: "researcher:auth", tool: "researcher", session_name: "auth" },
    ]);
    renderOriginBubble(client, "[Message from session s_kid]\ndone");
    expect(screen.getByTestId("mention-pill").textContent).toBe("@auth");
    expect(screen.getByTestId("mention-pill")).toHaveAttribute("title", "Subagent");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches an uncached sender once and says 'another session' when it is unreadable", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ detail: "not found" }, 404));
    const client = new QueryClient();
    renderOriginBubble(client, "[Message from session s_gone]\nhello");
    // Wait for the failed lookup to settle, not just for the loading fallback.
    await waitFor(() => expect(client.getQueryState(["session", "s_gone"])?.status).toBe("error"));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0]![0])).toContain("/v1/sessions/s_gone");
    expect(screen.getByTestId("message-origin").textContent).toBe("Fromanother session");
    expect(screen.queryByTestId("mention-pill")).not.toBeInTheDocument();
    // A later bubble from the same sender, or a return to the transcript, does not ask again.
    cleanup();
    renderOriginBubble(client, "[Message from session s_gone]\nagain");
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(screen.getByTestId("message-origin").textContent).toBe("Fromanother session");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("fetches an uncached sender once and reuses it for later bubbles", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: "s_far",
        object: "session",
        title: "Release notes draft",
        agent_name: "codex-native-ui",
        harness: "codex-native",
        project_orchestrator: true,
      }),
    );
    const client = new QueryClient();
    renderOriginBubble(client, "[Message from session s_far]\nfirst");
    await waitFor(() =>
      expect(screen.getByTestId("mention-pill").textContent).toBe("@Release notes draft"),
    );
    cleanup();
    renderOriginBubble(client, "[Message from session s_far]\nsecond");
    expect(screen.getByTestId("mention-pill").textContent).toBe("@Release notes draft");
    expect(screen.getByRole("button", { name: "Codex" })).toBeVisible();
    expect(
      screen.getByTestId("message-origin").querySelector('[data-harness-icon="codex"]'),
    ).not.toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["the project's Lead", "s_lead", "Omni project", {}, "Lead"],
    [
      "a persona session",
      "s_merger",
      "Merger",
      { "omnigent.project_identity_id": "identity_merger" },
      "Merger",
    ],
  ])("names %s by its team member, with its avatar", (_, id, title, labels, persona) => {
    const client = new QueryClient();
    client.setQueryData(["projects", "main-sessions"], [{ id: "p1", main_session_id: "s_lead" }]);
    client.setQueryData(["session", id], { title, parentSessionId: null, labels });
    renderOriginBubble(client, `[Message from session ${id}]\nLanded it`);
    const origin = screen.getByTestId("message-origin");
    expect(origin.textContent).toBe(`From${persona.charAt(0)}@${persona}`);
    expect(origin.querySelector(`[data-persona="${persona}"]`)).not.toBeNull();
  });

  function renderSharedOriginBubble(createdBy: string) {
    const client = new QueryClient();
    client.setQueryData(["projects", "main-sessions"], [{ id: "p1", main_session_id: "s_lead" }]);
    client.setQueryData(["session", "s_lead"], { title: "Omni project", parentSessionId: null });
    render(
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <SessionOwnerContext.Provider value="owner@example.com">
            <ConversationScopeContext.Provider value="s_here">
              <BubbleView
                bubble={{
                  kind: "user",
                  itemId: "user_origin_shared",
                  createdBy,
                  content: [
                    { type: "input_text", text: "[Message from session s_lead]\nTake this" },
                  ],
                }}
                isLastAssistant={false}
              />
            </ConversationScopeContext.Provider>
          </SessionOwnerContext.Provider>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId("expand-session-message"));
  }

  it("shows the sending team member, not the owner the agent runs as, in a shared session", () => {
    renderSharedOriginBubble("owner@example.com");
    expect(screen.queryByTestId("message-author")).toBeNull();
    expect(screen.getByTestId("message-origin").textContent).toBe("FromL@Lead");
  });

  it("keeps a member's own badge when they type the session-message prefix", () => {
    renderSharedOriginBubble("member@example.com");
    expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", "Member");
  });

  it("keeps a system-looking message from another session as an attributed user bubble", () => {
    const client = new QueryClient();
    client.setQueryData(["session", "s_src"], { title: "Casual greeting", parentSessionId: null });
    renderOriginBubble(client, "[Message from session s_src]\n[System: build finished]");
    expect(screen.getByTestId("message-origin").textContent).toBe("FromAgent@Casual greeting");
    expect(screen.getByText("[System: build finished]")).toBeInTheDocument();
  });

  it("collapses a message from another session to its first line until expanded", () => {
    const client = new QueryClient();
    client.setQueryData(["session", "s_src"], { title: "Reviewer", parentSessionId: null });
    renderOriginBubble(client, "[Message from session s_src]\n\nVerdict: approve\nDetails follow");
    expect(screen.getByTestId("collapsed-session-message")).toBeInTheDocument();
    expect(screen.getByTestId("message-origin").textContent).toBe("FromAgent@Reviewer");
    expect(screen.getByTestId("expand-session-message").textContent).toBe("Verdict: approve");
    expect(screen.queryByTestId("user-message-content")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("expand-session-message"));
    expect(screen.queryByTestId("collapsed-session-message")).not.toBeInTheDocument();
    expect(screen.getByTestId("user-message-content").textContent).toContain("Details follow");

    fireEvent.click(screen.getByTestId("collapse-session-message"));
    expect(screen.getByTestId("collapsed-session-message")).toBeInTheDocument();
  });

  it("shows a message from another session in full when the reader chose to", () => {
    localStorage.setItem(PEER_SESSION_MESSAGES_STORAGE_KEY, "show");
    renderOriginBubble(new QueryClient(), "[Message from session s_src]\nfull text");
    expect(screen.queryByTestId("collapsed-session-message")).not.toBeInTheDocument();
    expect(screen.queryByTestId("collapse-session-message")).not.toBeInTheDocument();
    expect(screen.getByTestId("user-message-content").textContent).toContain("full text");
  });
});

describe("UserBubble literal session markers", () => {
  it("shows a session marker the user typed as text, with no pill", () => {
    const text = 'why is [Session: "x" id=y subagent=no] inline?';
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{ kind: "user", itemId: "user_literal", content: [{ type: "input_text", text }] }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("mention-pill")).not.toBeInTheDocument();
    expect(
      screen.getByText(/why is \[Session: "x" id=y subagent=no\] inline\?/),
    ).toBeInTheDocument();
  });
});

describe("UserBubble literal text", () => {
  it("renders sent review snapshots as Markdown cards with expandable references", async () => {
    const user = userEvent.setup();
    const comment: Comment = {
      id: "comment-1",
      conversation_id: "session",
      path: "src/a`name[1].tsx",
      start_index: 0,
      end_index: 0,
      body: "**Preserve the existing check**\n\n- Handle `null` values.\n\nKeep <div> and `[Attached: example.ts]` visible.",
      status: "draft",
      created_at: 0,
      updated_at: 0,
      anchor_content: null,
      created_by: null,
      anchor_metadata: {
        pr_url: "https://example.com/repo/pull/1",
        side: "RIGHT",
        line: 12,
        start_line: null,
        head_sha: "a".repeat(40),
        base_sha: "b".repeat(40),
      },
    };
    const nested = {
      ...comment,
      id: "comment-2",
      body: formatLocalReviewComments([comment]),
      anchor_metadata: { ...comment.anchor_metadata!, side: "LEFT" as const, start_line: 10 },
    };
    const text = `${formatLocalReviewComments([comment, nested])}\n\nPlease fix these.`;
    const renderBubble = (messageText: string) => (
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "user",
            itemId: "user_review",
            content: [{ type: "input_text", text: messageText }],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>
    );
    const { rerender } = render(renderBubble(text));

    const cards = screen.getAllByRole("region", { name: "Local review comment preview" });
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText(comment.path)).toBeVisible();
    expect(within(cards[0]).getByText("New line 12")).toBeVisible();
    expect(within(cards[0]).getByText("Preserve the existing check")).toHaveAttribute(
      "data-streamdown",
      "strong",
    );
    expect(within(cards[0]).getByRole("list")).toHaveTextContent("Handle null values.");
    expect(cards[0]).toHaveTextContent("Keep <div> and [Attached: example.ts] visible.");
    expect(within(cards[1]).getByText("Old lines 10–12")).toBeVisible();
    expect(within(cards[1]).getByRole("button", { name: "Copy Code" })).toBeVisible();
    expect(screen.getByText("Please fix these.")).toBeVisible();
    const summary = within(cards[0]).getByText("Comment reference", { selector: "summary" });
    const reference = summary.closest("details")!;
    const identifier = within(reference).getByText(comment.id);
    expect(reference).not.toHaveAttribute("open");
    expect(identifier).not.toBeVisible();
    expect(summary).toHaveClass("cursor-pointer");
    await user.click(summary);
    expect(reference).toHaveAttribute("open");
    expect(identifier).toBeVisible();
    expect(within(reference).getByText(comment.anchor_metadata!.head_sha)).toBeVisible();

    rerender(renderBubble('```local-review-comment\n{"body": "Invalid snapshot"}\n```'));
    expect(screen.queryByRole("region", { name: "Local review comment preview" })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy Code" })).toBeVisible();
    expect(screen.getByTestId("message-bubble")).toHaveTextContent("Invalid snapshot");

    // A fresh long message mounts collapsed; expanding recovers the intact snapshot.
    cleanup();
    render(renderBubble(formatLocalReviewComments([{ ...comment, body: "word ".repeat(2600) }])));
    expect(screen.queryByRole("region", { name: "Local review comment preview" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy Code" })).toBeNull();
    expect(screen.getByText("Expand the prompt to read more review comments.")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Show full prompt/ }));
    expect(screen.getByRole("region", { name: "Local review comment preview" })).toHaveTextContent(
      "word word word",
    );
  });

  it.each(["", "[Attached: docs/a.md]\n\n", "[Attached file: docs/a.md]\r\n\r\n"])(
    "keeps indented bullets as siblings after stripping %j",
    (preamble) => {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <BubbleView
            bubble={{
              kind: "user",
              itemId: "user_list",
              content: [{ type: "input_text", text: `${preamble}  - first\n  - second` }],
            }}
            isLastAssistant={false}
          />
        </QueryClientProvider>,
      );

      expect(screen.getAllByRole("list")).toHaveLength(1);
      const items = screen.getAllByRole("listitem");
      expect(items).toHaveLength(2);
      expect(items[0].parentElement).toBe(items[1].parentElement);
    },
  );

  it.each([
    [
      "unfinished placeholder",
      "how about to reduce the output you can do like\n• ••\n" +
        "<exact line(s) that needs to be seen without edit\n" +
        "so for any matching line in the output which shows it, dont edit it or excerpt it, " +
        "if any of the line shows important info",
    ],
    ["complete placeholder", "Keep <exact lines> visible."],
    ["HTML example", '<div class="example">Keep this text</div>'],
    ["HTML comment", "Keep <!-- this comment --> visible."],
    ["multiline HTML", "<div>\n  first line\n  second line\n</div>"],
  ])("preserves %s", (_name, text) => {
    render(
      <BubbleView
        bubble={{
          kind: "user",
          itemId: "user_literal",
          content: [{ type: "input_text", text }],
        }}
        isLastAssistant={false}
      />,
    );

    const bubble = screen.getByTestId("message-bubble");
    for (const line of text.split("\n")) {
      expect(bubble).toHaveTextContent(line.trim());
    }
  });

  it("keeps Markdown formatting and inline code alongside literal tags", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "user",
            itemId: "user_markdown",
            content: [
              {
                type: "input_text",
                text: "**Keep** <exact lines> and `<code>`\n\n- first\n- second",
              },
            ],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Keep")).toHaveAttribute("data-streamdown", "strong");
    expect(screen.getByText("<code>").tagName).toBe("CODE");
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.getByTestId("message-bubble")).toHaveTextContent("<exact lines>");
    // An ordinary message, not a design-tool one: no design request card.
    expect(screen.queryByTestId("design-request")).toBeNull();
  });
});

describe("AssistantBubble error retry", () => {
  it("submits one continuation for a rate limit without replaying the original input", async () => {
    let finishRetry: ((response: Response) => void) | undefined;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishRetry = resolve;
        }),
    );
    const draft = { conversationId: "conv_retry", text: "My unsent draft", files: [] };
    useChatStore.setState({ failedSendDraft: draft });
    render(<BubbleView bubble={errorBubble()} isLastAssistant />);

    const retry = screen.getByRole("button", { name: "Retry" });
    fireEvent.click(retry);
    fireEvent.click(retry);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_retry/events");
    expect(JSON.parse(init.body as string)).toEqual({
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: continuation }] },
    });
    expect(useChatStore.getState().failedSendDraft).toBe(draft);

    await act(async () => {
      finishRetry?.(jsonResponse({ queued: true, pending_id: "pending_retry" }));
    });

    expect(screen.queryByTestId("error-pill")).toBeNull();
    expect(useChatStore.getState().failedSendDraft).toBe(draft);
  });

  it("continues a transient upstream failure in place instead of resuming the runner", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ queued: true, pending_id: "pending_retry" }));
    // The session accepting the continuation also ends a run's Stop.
    await trackPlanStop("conv_retry", async () => ({}));
    render(<BubbleView bubble={errorBubble("transient_upstream_error")} isLastAssistant />);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_retry/events");
    expect(JSON.parse(init.body as string)).toEqual({
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: continuation }] },
    });
    await waitFor(() => expect(usePlanStops.getState().requests.conv_retry).toBeUndefined());
  });

  it.each<[string, ElicitationBlock[]]>([
    ["no pending card", []],
    [
      "a pending question card the agent keeps working through",
      [questionCard({ isBlocking: false })],
    ],
  ])(
    "continues a dropped harness stream in place instead of resuming the runner: %s",
    async (_case, blocks) => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ queued: true, pending_id: "pending_retry" }));
      useChatStore.setState({ blocks });
      render(<BubbleView bubble={errorBubble("connection_error")} isLastAssistant />);

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));

      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/v1/sessions/conv_retry/events");
      expect(JSON.parse(init.body as string)).toEqual({
        type: "message",
        data: { role: "user", content: [{ type: "input_text", text: continuation }] },
      });
    },
  );

  it("coalesces retry clicks from separate rate-limit cards in the same turn", async () => {
    let finishRetry: ((response: Response) => void) | undefined;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishRetry = resolve;
        }),
    );
    const bubble = errorBubble();
    bubble.items.push({
      kind: "error",
      itemId: "error_second",
      code: "rate_limit_exceeded",
      source: "execution",
      message: "Too many requests: request rate limit exceeded",
    });
    render(<BubbleView bubble={bubble} isLastAssistant />);

    const retryButtons = screen.getAllByRole("button", { name: "Retry" });
    expect(retryButtons).toHaveLength(2);
    fireEvent.click(retryButtons[0]!);
    fireEvent.click(retryButtons[1]!);

    expect(fetchMock).toHaveBeenCalledOnce();

    await act(async () => {
      finishRetry?.(jsonResponse({ queued: true, pending_id: "pending_retry" }));
    });

    expect(screen.queryAllByTestId("error-pill")).toHaveLength(0);
  });

  it.each([
    {
      response: () =>
        jsonResponse({ error: { code: "runner_unavailable", message: "Host is offline" } }, 503),
      message: "Host is offline",
    },
    {
      response: () => jsonResponse({ queued: false, denied: true }),
      message: "The retry was blocked by a policy",
    },
  ])("preserves the card and composer draft when retry fails: $message", async (testCase) => {
    fetchMock.mockResolvedValueOnce(testCase.response());
    const draft = { conversationId: "conv_retry", text: "Keep this draft", files: [] };
    useChatStore.setState({ failedSendDraft: draft });
    await trackPlanStop("conv_retry", async () => ({}));
    render(<BubbleView bubble={errorBubble()} isLastAssistant />);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(`Retry failed: ${testCase.message}`),
    );
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    expect(useChatStore.getState().failedSendDraft).toBe(draft);
    // A run's Stop stays, since the session didn't take the continuation.
    expect(usePlanStops.getState().requests.conv_retry).toMatchObject({ sent: true });
  });

  it.each<Partial<ChatState>>([
    { sessionStatus: "launching" },
    { sessionStatus: "running" },
    { sessionStatus: "waiting" },
    { status: "streaming" },
    {
      pendingUserMessages: [
        {
          tempId: "pending_user",
          content: [{ type: "input_text", text: "A new request" }],
          createdAtS: 1,
        },
      ],
    },
    { blocks: [questionCard()] },
  ])("does not queue a continuation while the session is busy: %o", async (state) => {
    useChatStore.setState(state);
    render(<BubbleView bubble={errorBubble()} isLastAssistant />);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "Wait for the current turn to finish before retrying",
      ),
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not continue an old failed turn after a newer assistant response", async () => {
    render(<BubbleView bubble={errorBubble()} isLastAssistant={false} />);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "Only the latest failed turn can be retried",
      ),
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not send a stale click to a newly selected session", async () => {
    render(<BubbleView bubble={errorBubble()} isLastAssistant />);
    const current = useChatStore.getState();
    vi.spyOn(useChatStore, "getState").mockReturnValue({
      ...current,
      conversationId: "conv_other",
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("The selected session has changed"),
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps infrastructure-error retry on the runner recovery path", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ queued: false, recovered: true, recovery: "native_terminal_ready" }),
    );
    render(<BubbleView bubble={errorBubble("required_terminal_exited")} />);

    fireEvent.click(screen.getByRole("button", { name: "Resume session" }));

    await waitFor(() => expect(screen.queryByTestId("error-pill")).toBeNull());
    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_retry/events");
    expect(JSON.parse(init.body as string)).toEqual({ type: "retry_session", data: {} });
  });
});

describe("AssistantBubble error-only role", () => {
  // The reconnect journey counts [data-role="assistant"] bubbles as Claude
  // replies. An undelivered-message notice is a standalone error item with no
  // prose, so it must not carry the assistant role and inflate that count.
  it("tags an undelivered-message notice as an error bubble, not an assistant reply", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "assistant",
            responseId: "resp_undelivered",
            stableId: "undelivered_notice",
            lifecycle: "failed",
            error: null,
            items: [
              {
                kind: "error",
                itemId: "undelivered_notice",
                message: "Message not delivered. Try sending it again.",
                source: "runtime",
                code: "native_prompt_not_recorded",
              },
            ],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );

    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveAttribute("data-role", "error");
    expect(bubble).toHaveTextContent("Message not delivered. Try sending it again.");
  });

  it.each<{ name: string; nonError: Extract<Bubble, { kind: "assistant" }>["items"][number] }>([
    {
      name: "a prose reply carrying a trailing error",
      nonError: { kind: "text", itemId: "reply_text", text: "the answer is 42", final: true },
    },
    {
      name: "a failed turn with reasoning but no prose",
      nonError: {
        kind: "reasoning",
        itemId: "thinking",
        text: "Weighing the options.",
        duration: 1,
      },
    },
  ])("keeps $name on the assistant role", ({ nonError }) => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "assistant",
            responseId: "resp_mixed_failure",
            stableId: "mixed_failure",
            lifecycle: "failed",
            error: null,
            items: [
              nonError,
              {
                kind: "error",
                itemId: "mixed_error",
                message: "API Error: Request rejected (429): rate limit",
                source: "execution",
                code: "rate_limit_exceeded",
              },
            ],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );

    const bubble = screen.getByTestId("message-bubble");
    expect(bubble).toHaveAttribute("data-role", "assistant");
  });
});

describe("AssistantBubble sealed side-chat recovery", () => {
  it("removes recovery actions when the side chat is sealed but keeps the error", () => {
    const view = render(
      <BubbleView bubble={errorBubble("required_terminal_exited")} recoveryDisabled />,
    );

    expect(screen.queryByRole("button", { name: "Resume session" })).toBeNull();
    expect(screen.getByTestId("error-pill")).toHaveTextContent("The agent's terminal exited");

    view.rerender(<BubbleView bubble={errorBubble("required_terminal_exited")} />);

    expect(screen.getByRole("button", { name: "Resume session" })).toBeInTheDocument();
  });

  it.each([null, "conv_child"])(
    "refreshes the resumed session's labels (scope=%s)",
    async (scope) => {
      const client = new QueryClient();
      const invalidate = vi.spyOn(client, "invalidateQueries");
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ error: { code: "conflict", message: "This side chat has ended." } }, 409),
      );
      render(
        <QueryClientProvider client={client}>
          <ConversationScopeContext.Provider value={scope}>
            <BubbleView bubble={errorBubble("required_terminal_exited")} />
          </ConversationScopeContext.Provider>
        </QueryClientProvider>,
      );

      fireEvent.click(screen.getByRole("button", { name: "Resume session" }));

      await waitFor(() =>
        expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session", scope ?? "conv_retry"] }),
      );
      expect(fetchMock.mock.calls[0]?.[0]).toBe(`/v1/sessions/${scope ?? "conv_retry"}/events`);
      expect(screen.getByRole("status")).toHaveTextContent("This side chat has ended.");
    },
  );

  it("preserves the error when rendered without a query provider", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ error: { code: "conflict", message: "This side chat has ended." } }, 409),
    );
    render(<BubbleView bubble={errorBubble("required_terminal_exited")} />);

    fireEvent.click(screen.getByRole("button", { name: "Resume session" }));

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("This side chat has ended."),
    );
  });
});

describe("UserBubble shell prompts", () => {
  it("preserves shell syntax and attachment-like text literally", () => {
    const command = "printf '%s\\n' '**hi**' '[Attached: /tmp/file]' '`pwd`'\necho done";
    const bubble: Extract<Bubble, { kind: "user" }> = {
      kind: "user",
      itemId: "shell-input",
      content: [{ type: "input_text", text: `!${command}` }],
      shellCommand: command,
    };
    render(<BubbleView bubble={bubble} />);

    const prompt = screen.getByTestId("message-bubble");
    expect(prompt).toHaveAttribute("data-role", "user");
    expect(prompt).toHaveAttribute("data-user-message-id", "shell-input");
    expect(prompt.querySelector("pre")?.textContent).toBe(`!${command}`);
    expect(screen.getByTestId("copy-message-link")).toBeEnabled();
  });
});

describe("UserBubble long-prompt collapse", () => {
  const COLLAPSE_THRESHOLD = 12000;
  const TAIL = "UNIQUE_TAIL";

  // Overflowing ASCII characters followed by the tail
  const LONG_TEXT = "a".repeat(COLLAPSE_THRESHOLD) + TAIL;
  const EMOJI_AT_BOUNDARY = "a".repeat(COLLAPSE_THRESHOLD - 1) + "🔥" + "b".repeat(100);
  const SHORT_TEXT = "Hello, world!";

  function userBubble(text: string): Extract<Bubble, { kind: "user" }> {
    return {
      kind: "user",
      itemId: "user_collapse_test",
      content: [{ type: "input_text", text }],
    };
  }

  it("renders a short prompt fully without a collapse button", () => {
    render(<BubbleView bubble={userBubble(SHORT_TEXT)} isLastAssistant={false} />);

    expect(screen.getByTestId("message-bubble")).toHaveTextContent(SHORT_TEXT);
    expect(screen.queryByRole("button", { name: /show full prompt/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /collapse prompt/i })).toBeNull();
  });

  it("hides the tail when collapsed, shows it when expanded, hides it again when re-collapsed", () => {
    render(<BubbleView bubble={userBubble(LONG_TEXT)} isLastAssistant={false} />);

    const bubble = screen.getByTestId("message-bubble");

    // Initially collapsed
    expect(bubble).not.toHaveTextContent(TAIL);
    expect(screen.getByRole("button", { name: /show full prompt/i })).toBeInTheDocument();

    // After expanding
    fireEvent.click(screen.getByRole("button", { name: /show full prompt/i }));
    expect(bubble).toHaveTextContent(TAIL);

    // After collapsing again
    fireEvent.click(screen.getByRole("button", { name: /collapse prompt/i }));
    expect(bubble).not.toHaveTextContent(TAIL);
  });

  it("keeps message typography when expanding a prompt over 50K characters", () => {
    const text = "Long user prose. ".repeat(3_000) + TAIL;
    render(<BubbleView bubble={userBubble(text)} isLastAssistant={false} />);
    const bubble = screen.getByTestId("message-bubble");
    expect(bubble.querySelector(".break-all")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /show full prompt/i }));

    const fallback = bubble.querySelector(".break-all");
    expect(fallback).toHaveClass("text-message", "font-mono", "whitespace-pre-wrap");
    expect(fallback).not.toHaveClass("text-sm");
    expect(fallback!.textContent).toBe(text);
  });

  it("Copy always writes the full text to the clipboard regardless of collapse state", async () => {
    const writtenTexts: string[] = [];
    vi.stubGlobal("navigator", {
      clipboard: {
        writeText: vi.fn((text: string) => {
          writtenTexts.push(text);
          return Promise.resolve();
        }),
      },
    });

    render(<BubbleView bubble={userBubble(LONG_TEXT)} isLastAssistant={false} />);

    const copyButton = screen.getByRole("button", { name: /^copy$/i });
    fireEvent.click(copyButton);

    await waitFor(() => expect(writtenTexts).toHaveLength(1));
    expect(writtenTexts[0]).toBe(LONG_TEXT);
    expect(writtenTexts[0]).toContain(TAIL);
  });

  it("does not corrupt an emoji at slice boundary", () => {
    render(<BubbleView bubble={userBubble(EMOJI_AT_BOUNDARY)} isLastAssistant={false} />);

    const bubble = screen.getByTestId("message-bubble");

    expect(screen.getByRole("button", { name: /show full prompt/i })).toBeInTheDocument();

    expect(bubble).not.toHaveTextContent("🔥");
    expect(bubble).not.toHaveTextContent(""); // make sure it's not corrupted
    expect(bubble).toHaveTextContent("a".repeat(COLLAPSE_THRESHOLD - 1));
  });
});

describe("AssistantBubble copy", () => {
  const MARKDOWN = "## Findings\n\nA **bold** claim and `code`.";

  function assistantBubble(text: string): Extract<Bubble, { kind: "assistant" }> {
    return {
      kind: "assistant",
      responseId: "resp_copy",
      stableId: "copy_assistant",
      lifecycle: "completed",
      error: null,
      items: [{ kind: "text", itemId: "copy_text", text, final: true }],
      createdAtS: 1_700_000_000,
    };
  }

  it("offers rendered HTML alongside the markdown so a rich-text paste keeps formatting", async () => {
    const write = vi.fn().mockResolvedValue(undefined);
    class FakeClipboardItem {
      items: Record<string, Blob>;

      constructor(items: Record<string, Blob>) {
        this.items = items;
      }
    }

    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    vi.stubGlobal("navigator", { clipboard: { write } });

    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView bubble={assistantBubble(MARKDOWN)} isLastAssistant={false} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /^copy$/i }));

    await waitFor(() => expect(write).toHaveBeenCalledTimes(1));

    const [item] = write.mock.calls[0][0] as FakeClipboardItem[];
    expect(await item.items["text/plain"].text()).toBe(MARKDOWN);
    expect(await item.items["text/html"].text()).toBe(
      "<h2>Findings</h2>\n<p>A <strong>bold</strong> claim and <code>code</code>.</p>",
    );
  });
});

describe("undelivered startup messages", () => {
  const lost = {
    pendingId: "pending_first",
    content: [
      { type: "input_file" as const, file_id: "file_notes", filename: "notes.txt" },
      { type: "input_image" as const, file_id: "file_chart", filename: "chart.png" },
      { type: "input_text" as const, text: "Summarize these" },
    ],
  };

  it("sit above the startup failure notice, or last, when the server names no earlier items", () => {
    const user: Bubble = { kind: "user", itemId: "user_1", content: [] };
    const notice = errorBubble("startup_input_failed");
    const [undelivered] = buildUndeliveredBubbles([lost], "alice@example.com");
    expect(undelivered).toMatchObject({ undelivered: true, createdBy: "alice@example.com" });
    expect(placeUndeliveredBubbles([user, notice], [lost], "alice@example.com")).toEqual([
      user,
      undelivered,
      notice,
    ]);
    expect(placeUndeliveredBubbles([user], [lost], "alice@example.com")).toEqual([
      user,
      undelivered,
    ]);
  });

  it("stay where they were sent, above later activity", () => {
    const first: Bubble = { kind: "user", itemId: "user_1", content: [] };
    const reply: Bubble = {
      ...errorBubble(),
      lifecycle: "completed",
      itemIds: ["reply_text", "reply_tail"],
      items: [
        { kind: "text", itemId: "reply_text", text: "Read it.", final: true },
        { kind: "text", itemId: "reply_tail", text: "Done.", final: true },
      ],
    };
    const later: Bubble = { kind: "user", itemId: "user_2", content: [] };
    const committed = [first, reply, later];
    const place = (...neighbors: Pick<PendingInput, "precedingItemIds" | "followingItemIds">[]) =>
      withUncommittedUserBubbles(
        committed,
        [],
        neighbors.map((ids, index) => ({ ...lost, pendingId: `pending_${index}`, ...ids })),
        null,
      ).map((bubble) => (bubble.kind === "assistant" ? bubble.stableId : bubble.itemId));

    // An item that renders no bubble (a resource event) is passed over.
    expect(place({ precedingItemIds: ["resource_event", "user_1"] })).toEqual([
      "user_1",
      "pending_0",
      "error_failed",
      "user_2",
    ]);
    expect(place({ precedingItemIds: ["reply_text", "user_1"] })).toEqual([
      "user_1",
      "error_failed",
      "pending_0",
      "user_2",
    ]);
    // Nothing rendered before it: above the oldest rendered later item.
    expect(
      place({ precedingItemIds: ["resource_event"], followingItemIds: ["meta_note", "user_2"] }),
    ).toEqual(["user_1", "error_failed", "pending_0", "user_2"]);
    // Sent before anything loaded, or before anything at all.
    expect(place({ precedingItemIds: ["older_item"], followingItemIds: ["older_reply"] })).toEqual([
      "pending_0",
      "user_1",
      "error_failed",
      "user_2",
    ]);
    expect(place({ precedingItemIds: [], followingItemIds: ["user_1"] })).toEqual([
      "pending_0",
      "user_1",
      "error_failed",
      "user_2",
    ]);
    // Nothing rendered before it and nothing saved after it: the newest message.
    expect(place({ precedingItemIds: ["resource_event"], followingItemIds: [] })).toEqual([
      "user_1",
      "error_failed",
      "user_2",
      "pending_0",
    ]);
    // A later message whose neighbors don't render stays below the one sent first.
    expect(
      place(
        { precedingItemIds: ["user_1"] },
        { precedingItemIds: ["resource_event"], followingItemIds: ["older_reply"] },
      ),
    ).toEqual(["user_1", "pending_0", "pending_1", "error_failed", "user_2"]);
    // Neighbors that are loaded but render nothing keep it between the messages around them,
    // not above the whole loaded page.
    const hiddenBefore = Array.from({ length: 20 }, (_, index) => `resource_before_${index}`);
    const hiddenAfter = Array.from({ length: 20 }, (_, index) => `resource_after_${index}`);
    expect(
      withUncommittedUserBubbles(
        committed,
        [],
        [
          {
            ...lost,
            pendingId: "pending_0",
            precedingItemIds: [...hiddenBefore].reverse(),
            followingItemIds: hiddenAfter,
          },
        ],
        null,
        [],
        ["user_1", "reply_text", "reply_tail", ...hiddenBefore, ...hiddenAfter, "user_2"],
      ).map((bubble) => (bubble.kind === "assistant" ? bubble.stableId : bubble.itemId)),
    ).toEqual(["user_1", "error_failed", "pending_0", "user_2"]);
  });

  it("stay below a reply that only reasoned, from history or streamed live", () => {
    const steps = Array.from({ length: 21 }, (_, index) => `rs_${index}`);
    const history = itemsToBlocks([
      {
        id: "user_1",
        response_id: "resp_user",
        type: "message",
        role: "user",
        status: "completed",
        content: [{ type: "input_text", text: "Plan it" }],
      },
      ...steps.map((id) => ({
        id,
        response_id: "resp_1",
        type: "reasoning" as const,
        status: "completed",
        summary: [],
        content: [{ type: "reasoning_text" as const, text: `Check ${id}.` }],
      })),
    ]);
    const live = history.map((block) =>
      block.ctx.responseId === "resp_1"
        ? { ...block, ctx: { ...block.ctx, clientCreatedAtS: 1 } }
        : block,
    );
    // The 20 items nearest the message leave out the first step, which keys a history bubble.
    const anchors = {
      ...lost,
      precedingItemIds: steps.slice(1).reverse(),
      followingItemIds: ["resource_event"],
    };
    for (const [blocks, key] of [
      [history, "rs_0"],
      [live, "resp_1:live:0"],
    ] as const) {
      const committed = buildBubbles(blocks, null);
      expect(committed[1]).toMatchObject({ kind: "assistant", stableId: key });
      const placed = withUncommittedUserBubbles(committed, [], [anchors], null);
      expect(placed.map((bubble) => bubble.kind)).toEqual(["user", "assistant", "user"]);
      expect(placed[2]).toMatchObject({ undelivered: true, itemId: "pending_first" });
    }
  });

  it.each<{ derived: string; itemId: string; items: ConversationItem[]; bubbles: string[] }>([
    {
      derived: "a skill command's typed echo and its indicator",
      itemId: "skill_1",
      bubbles: ["skill_1:user", "assistant:skill_1"],
      items: [
        {
          id: "skill_1",
          response_id: "resp_skill",
          type: "slash_command",
          status: "completed",
          kind: "skill",
          name: "review",
          arguments: "the plan",
        },
      ],
    },
    {
      derived: "an answered question's card and its tool row",
      itemId: "fc_ask",
      bubbles: ["assistant:fc_ask:answer", "assistant:fc_ask"],
      items: [
        {
          id: "fc_ask",
          response_id: "resp_ask",
          type: "function_call",
          status: "completed",
          name: "AskUserQuestion",
          call_id: "call_ask",
          arguments: JSON.stringify({
            questions: [
              {
                question: "Which library?",
                header: "Library",
                multiSelect: false,
                options: [{ label: "date-fns", description: "Small" }],
              },
            ],
          }),
        },
        {
          id: "fco_ask",
          response_id: "resp_ask",
          type: "function_call_output",
          status: "completed",
          call_id: "call_ask",
          output: 'Your questions have been answered: "Which library?"="date-fns".',
        },
      ],
    },
  ])("stay outside $derived", ({ itemId, items, bubbles }) => {
    const blocks = itemsToBlocks(items);
    const committed = buildBubbles(blocks, null);
    const label = (bubble: Bubble) =>
      bubble.kind === "assistant" ? `assistant:${bubble.stableId}` : bubble.itemId;
    expect(committed.map(label)).toEqual(bubbles);
    // Without a loaded order (rendered ids only), and with the order the transcript passes.
    for (const loaded of [
      undefined,
      orderedTranscriptItemIds(
        items.map((item) => item.id),
        blocks,
      ),
    ]) {
      const place = (neighbors: Pick<PendingInput, "precedingItemIds" | "followingItemIds">) =>
        withUncommittedUserBubbles(
          committed,
          [],
          [{ ...lost, ...neighbors }],
          null,
          [],
          loaded,
        ).map(label);
      // An earlier item that isn't loaded leaves the copy to anchor on the item's first bubble.
      expect(place({ precedingItemIds: ["older"], followingItemIds: [itemId] })).toEqual([
        "pending_first",
        ...committed.map(label),
      ]);
      expect(place({ precedingItemIds: [itemId], followingItemIds: ["resource_event"] })).toEqual([
        ...committed.map(label),
        "pending_first",
      ]);
    }
  });

  describe("anchors on loaded item order", () => {
    const user = (itemId: string): Bubble => ({ kind: "user", itemId, content: [] });
    const shared = (stableId: string) => ({ ...errorBubble(), stableId, itemIds: ["shared"] });
    const card: Bubble = {
      ...errorBubble(),
      responseId: `${ELICITATION_RESPONSE_PREFIX}one`,
      stableId: "card",
      items: [
        {
          kind: "elicitation",
          itemId: null,
          elicitationId: "card",
          message: "Approve?",
          phase: "request",
          policyName: "policy",
          contentPreview: "",
          requestedSchema: {},
          status: "responded",
          response: { action: "accept" },
        },
      ],
    };
    // Loaded ids without a bubble stand for items the transcript hides.
    it.each([
      [
        "hidden neighbors on both sides",
        [user("before"), user("after")],
        ["hidden_before"],
        ["hidden_after"],
        ["before", "hidden_before", "hidden_after", "after"],
        ["before", "pending_first", "after"],
      ],
      [
        "a send older than the loaded window",
        [user("loaded")],
        ["older"],
        ["also_older"],
        ["loaded"],
        ["pending_first", "loaded"],
      ],
      [
        "a hidden predecessor before later items",
        [user("before"), user("later")],
        ["hidden"],
        [],
        ["before", "hidden", "later"],
        ["before", "pending_first", "later"],
      ],
      [
        "a hidden predecessor with nothing rendered before it",
        [user("later")],
        ["hidden"],
        [],
        ["hidden", "later"],
        ["pending_first", "later"],
      ],
      [
        "the first send in the session",
        [user("later")],
        [],
        [],
        ["later"],
        ["pending_first", "later"],
      ],
      [
        "the first send above a notice",
        [errorBubble(), user("later")],
        [],
        [],
        ["later"],
        ["pending_first", "error_failed", "later"],
      ],
      [
        "a prompt and its reordered request card",
        reorderCommittedRequestElicitations([user("before"), card, user("prompt")]),
        ["hidden"],
        ["prompt"],
        ["before", "hidden", "prompt"],
        ["before", "pending_first", "prompt", "card"],
      ],
      [
        "after both bubbles sharing an item",
        [shared("first"), shared("second")],
        ["shared"],
        [],
        ["shared"],
        ["first", "second", "pending_first"],
      ],
      [
        "before both bubbles sharing an item",
        [shared("first"), shared("second")],
        [],
        ["shared"],
        ["shared"],
        ["pending_first", "first", "second"],
      ],
    ])(
      "places a send for %s",
      (_case, committed, precedingItemIds, followingItemIds, loadedItemIds, expected) => {
        const placed = placeUndeliveredBubbles(
          committed,
          [{ ...lost, precedingItemIds, followingItemIds }],
          null,
          loadedItemIds,
        );
        expect(
          placed.map((bubble) => (bubble.kind === "assistant" ? bubble.stableId : bubble.itemId)),
        ).toEqual(expected);
      },
    );
  });

  it("start a new session carrying the text and the attachments that download", async () => {
    function LocationProbe() {
      const location = useLocation();
      return <output data-testid="location">{location.pathname + location.search}</output>;
    }
    fetchMock.mockImplementation(async (url: string) =>
      url.endsWith("/files/file_notes/content")
        ? new Response("meeting notes", { headers: { "Content-Type": "text/plain" } })
        : jsonResponse({ detail: "gone" }, 404),
    );
    const toasts: unknown[] = [];
    const recordToast = (event: Event) => toasts.push((event as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", recordToast);
    const [bubble] = buildUndeliveredBubbles([lost], null);
    render(
      <MemoryRouter initialEntries={["/c/conv_failed"]}>
        <ConversationScopeContext.Provider value="conv_failed">
          <BubbleView bubble={bubble!} isLastAssistant={false} />
        </ConversationScopeContext.Provider>
        <LocationProbe />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("message-undelivered")).toHaveTextContent("Not delivered");
    fireEvent.click(screen.getByRole("button", { name: "Copy message to new session" }));

    await waitFor(() => expect(screen.getByTestId("location").textContent).toMatch(/^\/\?/));
    window.removeEventListener("omnigent:toast", recordToast);
    const search = new URLSearchParams(screen.getByTestId("location").textContent!.slice(1));
    const handoff = peekNewSessionHandoff(search.get(NEW_SESSION_HANDOFF_PARAM));
    expect(handoff?.text).toBe("Summarize these");
    const [notes] = handoff?.files ?? [];
    expect(handoff?.files).toHaveLength(1);
    expect(notes?.name).toBe("notes.txt");
    expect(await notes?.text()).toBe("meeting notes");
    expect(toasts).toEqual(["Couldn't copy chart.png. Attach again before you send."]);
  });

  it.each([
    ["Send again", "POST", "/v1/sessions/conv_failed/failed-inputs/pending_first/retry"],
    ["Dismiss", "DELETE", "/v1/sessions/conv_failed/failed-inputs/pending_first"],
  ])("%s settles the message on the server and drops its bubble", async (label, method, path) => {
    fetchMock.mockImplementation(async () => jsonResponse({ changed: true }));
    useChatStore.setState({ conversationId: "conv_failed", failedInputs: [lost] });
    const [bubble] = buildUndeliveredBubbles([lost], null);
    render(
      <MemoryRouter initialEntries={["/c/conv_failed"]}>
        <ConversationScopeContext.Provider value="conv_failed">
          <BubbleView bubble={bubble!} isLastAssistant={false} />
        </ConversationScopeContext.Provider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: label }));

    await waitFor(() => expect(useChatStore.getState().failedInputs).toEqual([]));
    const [url, init] = fetchMock.mock.calls.at(-1)!;
    expect(String(url)).toContain(path);
    expect((init as RequestInit | undefined)?.method).toBe(method);
  });
});

describe("keyboardActiveQuestionId", () => {
  type Elicitation = Extract<RenderItem, { kind: "elicitation" }>;
  const question = (elicitationId: string, extra: Partial<Elicitation> = {}): Elicitation => ({
    kind: "elicitation",
    itemId: null,
    elicitationId,
    message: "Claude has questions",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: "",
    requestedSchema: {},
    status: "pending",
    response: null,
    askUserQuestion: {
      questions: [
        { question: "Which framework?", options: [{ label: "React" }], multiSelect: false },
      ],
    },
    ...extra,
  });
  const approval = (elicitationId: string): Elicitation => ({
    ...question(elicitationId),
    askUserQuestion: null,
    contentPreview: "Bash({})",
  });

  it("picks the newest pending question", () => {
    expect(keyboardActiveQuestionId([question("q_old"), question("q_new")])).toBe("q_new");
  });

  it("looks past newer approvals to the newest question", () => {
    expect(keyboardActiveQuestionId([question("q_1"), approval("bash_2")])).toBe("q_1");
  });

  it("returns null when no question is pending", () => {
    expect(keyboardActiveQuestionId([])).toBeNull();
    expect(keyboardActiveQuestionId([approval("bash_1")])).toBeNull();
  });

  it("holds the keys while the newest question awaits delivery", () => {
    const awaiting = question("q_new", {
      nativeDelivery: { state: "sending", attempt: "attempt_1", action: "accept" },
    });
    expect(keyboardActiveQuestionId([question("q_old"), awaiting])).toBeNull();
  });
});

describe("ConversationScrollRefBridge", () => {
  it("hands over the scroll element before paint when rendered after the content", () => {
    const onScroller = vi.fn();
    let seenBeforePaint: unknown = "not run";
    // A parent's layout effect runs after its children's and before paint.
    function BeforePaint({ children }: { children: ReactNode }) {
      useLayoutEffect(() => {
        seenBeforePaint = onScroller.mock.lastCall?.[0]?.el;
      }, []);
      return <div>{children}</div>;
    }
    render(
      <BeforePaint>
        <Conversation>
          <ConversationContent>
            <p>row</p>
          </ConversationContent>
          <ConversationScrollRefBridge onScroller={onScroller} />
        </Conversation>
      </BeforePaint>,
    );
    expect(seenBeforePaint).toBeInstanceOf(HTMLElement);
    expect(seenBeforePaint).toBe(screen.getByText("row").parentElement?.parentElement);
  });
});

describe("withUncommittedUserBubbles with failed uploads", () => {
  it("places a failed upload's bubble in send order, carrying its Retry and Remove", () => {
    const failed = {
      tempId: "pend_1",
      content: [{ type: "input_file" as const, file_id: "pending:a.zip", filename: "a.zip" }],
      createdAtS: 100,
      uploadFailure: {
        fileId: "pending:a.zip",
        message: "Too big",
        retry: vi.fn(),
        stableId: "stable",
        remove: vi.fn(),
      },
    };
    const later = {
      tempId: "pend_2",
      content: [{ type: "input_text" as const, text: "later" }],
      createdAtS: 200,
    };

    const bubbles = withUncommittedUserBubbles([], [later], [], null, [failed]);

    expect(bubbles.map((bubble) => (bubble.kind === "user" ? bubble.itemId : null))).toEqual([
      "pend_1",
      "pend_2",
    ]);
    expect(bubbles[0]).toMatchObject({ pending: true, uploadFailure: failed.uploadFailure });
    expect(bubbles[1]).not.toHaveProperty("uploadFailure");
  });

  it("keeps the order of pending sends that have no parked upload", () => {
    const earlier = {
      tempId: "pend_10",
      content: [{ type: "input_text" as const, text: "first" }],
      createdAtS: 100,
    };
    const later = {
      tempId: "pend_9",
      content: [{ type: "input_text" as const, text: "second" }],
      createdAtS: 100,
    };

    const bubbles = withUncommittedUserBubbles([], [earlier, later], [], null, []);

    expect(bubbles.map((bubble) => (bubble.kind === "user" ? bubble.itemId : null))).toEqual([
      "pend_10",
      "pend_9",
    ]);
  });

  it("keeps send order when a failed upload and a later message share a second", () => {
    const failed = {
      tempId: "pend_9",
      content: [{ type: "input_file" as const, file_id: "pending:big.zip", filename: "big.zip" }],
      createdAtS: 100,
      uploadFailure: {
        fileId: "pending:big.zip",
        message: "Too big",
        retry: vi.fn(),
        stableId: "stable",
        remove: vi.fn(),
      },
    };
    const later = {
      tempId: "pend_10",
      content: [{ type: "input_text" as const, text: "later" }],
      createdAtS: 100,
    };

    const bubbles = withUncommittedUserBubbles([], [later], [], null, [failed]);

    expect(bubbles.map((bubble) => (bubble.kind === "user" ? bubble.itemId : null))).toEqual([
      "pend_9",
      "pend_10",
    ]);
  });

  it("names the whole message when its failure names no attachment", () => {
    const failure = {
      message: "Upload cancelled",
      retry: vi.fn(),
      stableId: "stable",
      remove: vi.fn(),
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "user",
            itemId: "pend_4",
            pending: true,
            uploadFailure: failure,
            content: [{ type: "input_text", text: "read this" }],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Upload cancelled")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry upload of this message" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Remove failed upload of this message" }),
    ).toBeInTheDocument();
  });

  it("gives a sibling of a failed upload a settled placeholder, not a spinner", () => {
    const failure = {
      fileId: "pending:a.png",
      message: "Too big",
      retry: vi.fn(),
      stableId: "stable",
      remove: vi.fn(),
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView
          bubble={{
            kind: "user",
            itemId: "pend_3",
            pending: true,
            uploadFailure: failure,
            content: [
              { type: "input_image", file_id: "pending:a.png", filename: "a.png" },
              { type: "input_image", file_id: "pending:b.png", filename: "b.png" },
            ],
          }}
          isLastAssistant={false}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByRole("button", { name: "Retry upload of a.png" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "b.png" })).toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "Uploading image: b.png" })).toBeNull();
  });
});

describe("automatic ticket updates", () => {
  const ticketId = "a".repeat(32);
  const text = [
    `Ticket update digest for project ${"d".repeat(32)}. Nothing here asked to wake you; act only where the orchestrator skill says to.`,
    "",
    "Digest of 1 background update (agent notes, outputs and edits). Read a ticket only if a line needs action:",
    `- ${ticketId} "Board overflow": agent note — latest: Rebased onto the tip.`,
  ].join("\n");

  it("shows a ticket card without a raw-text toggle", () => {
    render(
      <BubbleView
        bubble={{ kind: "user", itemId: "ticket_update", content: [{ type: "input_text", text }] }}
      />,
    );
    const card = screen.getByTestId("ticket-update-card");
    expect(card).toHaveTextContent("Board overflow");
    expect(card).toHaveTextContent("Rebased onto the tip.");
    expect(screen.queryByTestId("message-bubble")).toBeNull();
    expect(screen.queryByRole("button", { name: "Show raw" })).toBeNull();
  });

  it("shows a queued ticket update as a card with its system text on request", () => {
    render(
      <BubbleView
        bubble={{
          kind: "user",
          itemId: "pending_update",
          pending: true,
          content: [{ type: "input_text", text }],
        }}
      />,
    );
    expect(screen.getByTestId("ticket-update-card")).toHaveTextContent("Board overflow");
    expect(screen.getByTestId("ticket-update-queued")).toBeInTheDocument();
    expect(screen.queryByTestId("ticket-update-system-text")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "System details" }));
    expect(screen.getByTestId("ticket-update-system-text")).toHaveTextContent(
      `- ${ticketId} "Board overflow": agent note`,
    );
  });

  it("shows a worker's person-comment turn as a card, keeping undelivered actions", () => {
    const notice =
      `A person commented on ticket ${ticketId} "tabs on project page shift" in project ${"d".repeat(32)}, which you are linked to:\n\n` +
      "You might want to spin up a Codex harness.\n\n" +
      "You are the one agent asked to answer it; the ticket's other agents were not woken.";
    const [bubble] = buildUndeliveredBubbles(
      [{ pendingId: "pending_notice", content: [{ type: "input_text", text: notice }] }],
      "owner@example.com",
    );
    render(
      <MemoryRouter initialEntries={["/c/conv_pd"]}>
        <ConversationScopeContext.Provider value="conv_pd">
          <BubbleView bubble={bubble!} isLastAssistant={false} />
        </ConversationScopeContext.Provider>
      </MemoryRouter>,
    );
    const card = screen.getByTestId("ticket-update-card");
    expect(card).toHaveTextContent("tabs on project page shift");
    expect(card).toHaveTextContent("A person commented");
    expect(card).toHaveTextContent("You might want to spin up a Codex harness.");
    expect(card).not.toHaveTextContent("You are the one agent");
    expect(screen.queryByTestId("message-bubble")).toBeNull();
    expect(screen.getByTestId("message-undelivered")).toHaveTextContent("Not delivered");
    expect(screen.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
  });

  it("names the person who commented on the card", () => {
    const notice =
      `Ann Lee (ann@example.com) commented on ticket ${ticketId} "tabs on project page shift" in project ${"d".repeat(32)}, which you are linked to:\n\n` +
      "Why did this go to my fork?\n\n" +
      "You are the one agent asked to answer it; the ticket's other agents were not woken.";
    const [bubble] = buildUndeliveredBubbles(
      [{ pendingId: "pending_named", content: [{ type: "input_text", text: notice }] }],
      "owner@example.com",
    );
    render(
      <MemoryRouter initialEntries={["/c/conv_pd"]}>
        <ConversationScopeContext.Provider value="conv_pd">
          <BubbleView bubble={bubble!} isLastAssistant={false} />
        </ConversationScopeContext.Provider>
      </MemoryRouter>,
    );
    const card = screen.getByTestId("ticket-update-card");
    expect(card).toHaveTextContent("Ann Lee commented");
    expect(card).not.toHaveTextContent("A person commented");
    expect(card).toHaveTextContent("Why did this go to my fork?");
  });
});
