import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type * as IdentityModule from "@/lib/identity";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { useChatStore } from "@/store/chatStore";
import {
  conv,
  defaultFetchHandler,
  fetchMock,
  mockResponse,
  seedConversationsCache,
} from "@/store/chatStore.testHarness";
import { SideChatSendToMain } from "./SideChatSendToMain";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
  };
});

vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: { id: "conv_parent", agentId: "agent_xyz" } }),
}));

const answer = {
  kind: "assistant",
  responseId: "r1",
  stableId: "a1",
  lifecycle: "completed",
  error: null,
  items: [{ kind: "text", itemId: "t1", text: "Use option B.", final: true }],
} as Bubble;

/** Fails the parent's message POST while `failing` is true; everything else is the default fake. */
function failParentPostsWhile(failing: () => boolean): string[] {
  const posted: string[] = [];
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/v1/sessions/conv_parent/events") && init?.method === "POST") {
      const content = JSON.parse(init.body as string).data.content as { text: string }[];
      posted.push(content.map((part) => part.text).join(""));
      if (failing()) return mockResponse({ detail: "slow down" }, { ok: false, status: 429 });
    }
    return defaultFetchHandler(input, init);
  });
  return posted;
}

function openDialog() {
  seedConversationsCache([conv("conv_parent", "idle")]);
  useChatStore.setState({ conversationId: "conv_parent", abortController: new AbortController() });
  render(<SideChatSendToMain parentId="conv_parent" bubbles={[answer]} />);
  return userEvent.setup();
}

describe("SideChatSendToMain against the real chat store", () => {
  afterEach(cleanup);

  it("keeps the edited text and reports the failure when the parent POST is rejected", async () => {
    let failing = true;
    const posted = failParentPostsWhile(() => failing);
    const user = openDialog();
    await user.click(screen.getByTestId("side-chat-send-to-main"));
    const text = screen.getByTestId("side-chat-send-to-main-text");
    await user.clear(text);
    await user.type(text, "Decision: option B");
    await user.click(screen.getByTestId("side-chat-send-to-main-confirm"));

    await screen.findByTestId("side-chat-send-to-main-error");
    expect(text).toHaveValue("Decision: option B");
    expect(screen.queryByText("Sent to the main chat")).toBeNull();
    expect(posted).toHaveLength(1);

    failing = false;
    await user.click(screen.getByTestId("side-chat-send-to-main-confirm"));
    await waitFor(() => expect(screen.queryByTestId("side-chat-send-to-main-text")).toBeNull());
    expect(posted).toEqual(["Decision: option B", "Decision: option B"]);
  });

  it("leaves the main composer's retry state alone", async () => {
    failParentPostsWhile(() => false);
    const restored = {
      conversationId: "conv_parent",
      stableId: "stable_failed",
      text: "earlier failed message",
      files: [],
      delivered: false,
    };
    const user = openDialog();
    useChatStore.setState({ pendingRetryStableId: "stable_failed", restoredSendDraft: restored });
    await user.click(screen.getByTestId("side-chat-send-to-main"));
    await user.click(screen.getByTestId("side-chat-send-to-main-confirm"));
    await waitFor(() => expect(screen.queryByTestId("side-chat-send-to-main-text")).toBeNull());

    expect(useChatStore.getState().pendingRetryStableId).toBe("stable_failed");
    expect(useChatStore.getState().restoredSendDraft).toEqual(restored);
  });
});
