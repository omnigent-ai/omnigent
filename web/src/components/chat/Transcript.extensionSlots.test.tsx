import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { StickToBottom } from "use-stick-to-bottom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as ExtensionSlotsModule from "@/shell/extensionSlots";
import type { TranscriptBanners } from "@/shell/extensionSlots";
import { useChatStore } from "@/store/chatStore";

import { Transcript } from "./Transcript";

// Unset, the shipped default runs. Set, it stands in for a downstream build's module.
const slots = vi.hoisted(() => ({
  banners: null as TranscriptBanners | null,
  calls: [] as { conversationId: string | null }[],
}));
vi.mock("@/shell/extensionSlots", async (importOriginal) => {
  const original = await importOriginal<typeof ExtensionSlotsModule>();
  return {
    ...original,
    useTranscriptBanners: (context: { conversationId: string | null }) => {
      slots.calls.push(context);
      return slots.banners ?? original.useTranscriptBanners(context);
    },
  };
});
// The built-in floating banners, always present here to show where the slot's goes.
vi.mock("@/components/StreamBudgetBanner", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  StreamBudgetBanner: () => <div data-testid="stream-budget-banner" />,
}));
vi.mock("@/pages/ChatIndicators", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  SandboxActionBanner: () => <div data-testid="sandbox-action-banner" />,
}));

beforeEach(() => {
  useChatStore.setState({ conversationId: "c1", blocks: [], loadedItemIds: [], failedInputs: [] });
});

afterEach(() => {
  cleanup();
  slots.banners = null;
  slots.calls = [];
  useChatStore.setState({ blocks: [], loadedItemIds: [], failedInputs: [], conversationId: null });
});

function renderTranscript() {
  const view = render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/c/c1"]}>
        <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
          <StickToBottom>
            <Transcript
              setConversationEl={vi.fn()}
              containerEl={null}
              scroller={null}
              setScroller={vi.fn()}
              sendScrollNonce={0}
              hasMoreHistory={false}
              loadingMoreHistory={false}
              isMobileViewport={false}
              showsWorking={false}
              agentsError={null}
              sandboxLaunching={false}
              spacerMeasureRef={{ current: null }}
            />
          </StickToBottom>
        </CapabilitiesProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const content = view.container.querySelector(".chat-conversation-content");
  if (!content) throw new Error("The transcript didn't render");
  const floating = screen.getByTestId("sandbox-action-banner").parentElement;
  return { content, floating };
}

describe("Transcript extension slot", () => {
  it("adds nothing and keeps the layout with the shipped default", () => {
    const { content, floating } = renderTranscript();
    expect(content).toHaveClass("pt-20");
    expect(content).not.toHaveClass("pt-4");
    expect([...(floating?.children ?? [])].map((el) => el.getAttribute("data-testid"))).toEqual([
      "stream-budget-banner",
      "sandbox-action-banner",
    ]);
    expect(slots.calls.at(-1)).toEqual({ conversationId: "c1" });
  });

  it("floats a downstream build's banner after the built-in ones without moving the content", () => {
    slots.banners = { floating: <div data-testid="floating-banner" /> };
    const { content, floating } = renderTranscript();
    expect([...(floating?.children ?? [])].map((el) => el.getAttribute("data-testid"))).toEqual([
      "stream-budget-banner",
      "sandbox-action-banner",
      "floating-banner",
    ]);
    expect(content).toHaveClass("pt-20");
    expect(content).not.toHaveClass("pt-4");
  });
});
