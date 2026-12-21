// Tests the transcript's side-chat anchors: the response action, the link under a response,
// and the feature flag that gates both.
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as SideChatAnchorsModule from "@/lib/sideChatAnchors";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { createSideChat } from "@/lib/sessionsApi";
import { fetchSideChats, sideChatsQueryKey, type SideChatRow } from "@/lib/sideChatAnchors";
import type { Session } from "@/lib/types";
import type { Bubble } from "@/lib/renderItems";
import { useChatStore } from "@/store/chatStore";
import { BubbleView } from "./chatBubbleParts";
import { SideChatAnchorsProvider, sideChatCountLabel } from "./sideChatAnchors";

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  createSideChat: vi.fn(),
}));
vi.mock("@/lib/sideChatAnchors", async (importOriginal) => ({
  ...(await importOriginal<typeof SideChatAnchorsModule>()),
  fetchSideChats: vi.fn(),
}));

// The real flag reader runs against this server info, so the tests flip the actual gate.
let mockFeatures: Record<string, boolean> = { side_chat_anchors: true };
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ features: mockFeatures }),
}));

vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: mockSession, isLoading: false, error: null }),
}));

const PARENT = "conv_parent";
let mockSession: Partial<Session> | null = { id: "conv_parent" };
const initialStoreState = useChatStore.getState();

function assistant(responseId: string, lifecycle: "completed" | "streaming" = "completed") {
  return {
    kind: "assistant",
    responseId,
    stableId: responseId,
    lifecycle,
    error: null,
    items: [
      { kind: "text", itemId: `${responseId}_text`, text: `Answer ${responseId}`, final: true },
    ],
  } satisfies Extract<Bubble, { kind: "assistant" }>;
}

function renderTranscript({
  harness = "claude-sdk",
  canStartSideChat = true,
  scope = null,
  responses = [assistant("resp_1"), assistant("resp_2")],
}: {
  harness?: string;
  canStartSideChat?: boolean;
  scope?: string | null;
  responses?: Extract<Bubble, { kind: "assistant" }>[];
} = {}) {
  return render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <SideChatAnchorsProvider
        conversationId={PARENT}
        harness={harness}
        canStartSideChat={canStartSideChat}
      >
        <ConversationScopeContext.Provider value={scope}>
          {responses.map((bubble) => (
            <BubbleView key={bubble.responseId} bubble={bubble} isLastAssistant={false} />
          ))}
        </ConversationScopeContext.Provider>
      </SideChatAnchorsProvider>
    </QueryClientProvider>,
  );
}

function listSideChats(rows: SideChatRow[]) {
  vi.mocked(fetchSideChats).mockResolvedValue(rows);
}

beforeEach(() => {
  mockSession = { id: PARENT };
  mockFeatures = { side_chat_anchors: true };
  useChatStore.setState({ ...initialStoreState, conversationId: PARENT, sideChatToOpen: null });
  vi.mocked(createSideChat).mockReset();
  vi.mocked(fetchSideChats).mockReset();
  listSideChats([]);
});

afterEach(() => cleanup());

describe("side chat from a response", () => {
  it("forks up to the chosen response and opens the new side chat", async () => {
    vi.mocked(createSideChat).mockResolvedValue({ childSessionId: "conv_side" });
    renderTranscript();

    fireEvent.click(screen.getAllByTestId("side-chat-from-response")[0]);

    await waitFor(() =>
      expect(useChatStore.getState().sideChatToOpen).toEqual({
        childId: "conv_side",
        parentId: PARENT,
      }),
    );
    expect(createSideChat).toHaveBeenCalledExactlyOnceWith(PARENT, undefined, {
      upToResponseId: "resp_1",
    });
  });

  it("shows the new side chat's link without a reload", async () => {
    vi.mocked(createSideChat).mockResolvedValue({ childSessionId: "conv_side" });
    renderTranscript();
    await waitFor(() => expect(fetchSideChats).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId("side-chat-link")).toBeNull();

    listSideChats([{ id: "conv_side", title: "Side chat", source_response_id: "resp_1" }]);
    fireEvent.click(screen.getAllByTestId("side-chat-from-response")[0]);

    expect(await screen.findByTestId("side-chat-link")).toHaveTextContent("1 side chat");
  });

  it("reports a failed fork and lets the user retry", async () => {
    const error = vi.spyOn(toast, "error").mockImplementation(() => "");
    vi.mocked(createSideChat)
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce({ childSessionId: "conv_side" });
    renderTranscript();

    fireEvent.click(screen.getAllByTestId("side-chat-from-response")[0]);
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Couldn't start a side chat for this session."),
    );
    expect(useChatStore.getState().sideChatToOpen).toBeNull();

    fireEvent.click(screen.getAllByTestId("side-chat-from-response")[0]);
    await waitFor(() => expect(useChatStore.getState().sideChatToOpen).not.toBeNull());
  });

  it.each([
    ["Codex forks its own side chats", { harness: "codex-native" }],
    ["the viewer can't start side chats", { canStartSideChat: false }],
    ["the bubble is inside a side chat", { scope: "conv_side" }],
    ["the response is still streaming", { responses: [assistant("resp_1", "streaming")] }],
  ])("is not offered when %s", (_name, options) => {
    renderTranscript(options);

    expect(screen.queryByTestId("side-chat-from-response")).toBeNull();
  });

  it.each([
    ["its parent id", { sideChatParentId: "conv_other" }],
    ["its side-chat label", { labels: { "omnigent.side_chat": "1" } }],
    ["no session yet", null],
  ])(
    "is not offered, with no links, in a side chat opened directly (%s)",
    async (_name, session) => {
      mockSession = session as Partial<Session> | null;
      listSideChats([{ id: "conv_side_1", title: "Side chat", source_response_id: "resp_1" }]);
      renderTranscript();

      await Promise.resolve();
      expect(screen.queryByTestId("side-chat-from-response")).toBeNull();
      expect(screen.queryByTestId("side-chat-link")).toBeNull();
      expect(fetchSideChats).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["the flag is off", { side_chat_anchors: false }],
    ["the server doesn't advertise the flag", {}],
  ])("is not offered, with no links or list read, when %s", async (_name, features) => {
    mockFeatures = features;
    listSideChats([{ id: "conv_side_1", title: "Side chat", source_response_id: "resp_1" }]);
    renderTranscript();

    await Promise.resolve();
    expect(screen.queryByTestId("side-chat-from-response")).toBeNull();
    expect(screen.queryByTestId("side-chat-link")).toBeNull();
    expect(fetchSideChats).not.toHaveBeenCalled();
  });

  it("does not refetch the shared list when a side chat opens while the flag is off", async () => {
    mockFeatures = { side_chat_anchors: false };
    listSideChats([]);
    // Stands in for the Workspace rail, which watches the same query.
    function RailObserver() {
      useQuery({
        queryKey: sideChatsQueryKey(PARENT),
        queryFn: ({ signal }) => fetchSideChats(PARENT, signal),
      });
      return null;
    }
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <RailObserver />
        <SideChatAnchorsProvider conversationId={PARENT} harness="claude-sdk" canStartSideChat>
          {null}
        </SideChatAnchorsProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchSideChats).toHaveBeenCalledTimes(1));

    useChatStore.getState().openSideChatWithDraft("conv_side", "", PARENT);
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 50);
    });

    expect(fetchSideChats).toHaveBeenCalledTimes(1);
  });

  it("is not offered outside the transcript provider", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BubbleView bubble={assistant("resp_1")} isLastAssistant={false} />
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("side-chat-from-response")).toBeNull();
  });
});

describe("side chat links under a response", () => {
  it("links one side chat under the response it was forked from", async () => {
    listSideChats([
      { id: "conv_side_1", title: "Side chat", source_response_id: "resp_1" },
      { id: "conv_other", title: "Side chat", source_response_id: null },
    ]);
    renderTranscript();

    const link = await screen.findByTestId("side-chat-link");
    expect(screen.getAllByTestId("side-chat-link")).toHaveLength(1);
    expect(link).toHaveTextContent("1 side chat");
    expect(link.closest('[data-message-id="resp_1"]')).not.toBeNull();

    fireEvent.click(link);

    expect(useChatStore.getState().sideChatToOpen).toEqual({
      childId: "conv_side_1",
      parentId: PARENT,
    });
  });

  it("offers a menu to pick among several side chats", async () => {
    listSideChats([
      {
        id: "conv_side_2",
        title: "Check the migration",
        created_at: 200,
        source_response_id: "resp_2",
      },
      {
        id: "conv_side_1",
        title: "Check the build",
        created_at: 100,
        source_response_id: "resp_2",
      },
    ]);
    renderTranscript();

    const trigger = await screen.findByTestId("side-chat-link");
    expect(trigger).toHaveTextContent("2 side chats");
    await userEvent.click(trigger);
    const items = await screen.findAllByTestId("side-chat-link-item");
    expect(items.map((item) => item.textContent)).toEqual([
      "Check the build",
      "Check the migration",
    ]);
    await userEvent.click(items[1]);

    expect(useChatStore.getState().sideChatToOpen).toEqual({
      childId: "conv_side_2",
      parentId: PARENT,
    });
  });

  it("shows no link for side chats created before anchors were recorded", async () => {
    listSideChats([{ id: "conv_old", title: "Side chat" }]);
    renderTranscript();

    await waitFor(() => expect(fetchSideChats).toHaveBeenCalled());
    expect(screen.queryByTestId("side-chat-link")).toBeNull();
  });

  it("shows no link inside a side chat's own transcript", async () => {
    listSideChats([{ id: "conv_side_1", title: "Side chat", source_response_id: "resp_1" }]);
    renderTranscript({ scope: "conv_side_1" });

    await waitFor(() => expect(fetchSideChats).toHaveBeenCalled());
    expect(screen.queryByTestId("side-chat-link")).toBeNull();
  });

  it("does not read the list for a viewer who can't start side chats", () => {
    renderTranscript({ canStartSideChat: false });

    expect(fetchSideChats).not.toHaveBeenCalled();
  });
});

describe("sideChatCountLabel", () => {
  it.each([
    [1, "1 side chat"],
    [2, "2 side chats"],
    [11, "11 side chats"],
  ])("labels %i as %s", (count, label) => {
    expect(sideChatCountLabel(count)).toBe(label);
  });
});
