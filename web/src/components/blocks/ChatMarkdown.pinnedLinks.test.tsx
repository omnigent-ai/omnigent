import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { DisplayedTranscriptContext } from "@/components/chat/displayedTranscript";
import { Transcript } from "@/components/chat/Transcript";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";
import { ComposerSessionLinksMenu } from "@/components/composer/ComposerSessionLinks";
import {
  MAX_PINNED_SESSION_LINKS,
  pinSessionLink,
  resetPinnedSessionLinksForTests,
  usePinnedSessionLinks,
} from "@/lib/pinnedSessionLinks";
import { useChatStore } from "@/store/chatStore";
import { toast } from "sonner";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server.example.com",
}));

const viewer = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "conv-1",
  workspaceRoot: "/ws",
  workspaceHome: null,
};

afterEach(() => {
  cleanup();
  resetPinnedSessionLinksForTests();
  window.localStorage.clear();
});

describe("chat message link pins", () => {
  it("pins and unpins a message link in the session menu without changing its href", async () => {
    const user = userEvent.setup();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>
            {"[dashboard](http://localhost:3000/)"}
          </FilePathAwareMessageResponse>
          <ComposerSessionLinksMenu conversationId="conv-1" />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    const link = screen.getByRole("link", { name: "dashboard" });
    expect(link).toHaveAttribute("href", "http://localhost:3000/");
    await user.click(screen.getByRole("button", { name: "Pin dashboard" }));
    expect(screen.getByRole("button", { name: "Unpin dashboard" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await user.click(screen.getByRole("button", { name: "Session links" }));
    const menu = screen.getByRole("dialog", { name: "Session links" });
    expect(within(menu).getByRole("link", { name: /dashboard/ })).toHaveAttribute(
      "href",
      "http://localhost:3000/",
    );
    await user.keyboard("{Escape}");
    await user.click(screen.getByTestId("chat-link-pin"));
    await user.click(screen.getByRole("button", { name: "Session links" }));
    expect(
      within(screen.getByRole("dialog", { name: "Session links" })).getByText(/Nothing pinned yet/),
    ).toBeVisible();
  });

  it("reports the pin cap from a message without replacing a saved link", async () => {
    const user = userEvent.setup();
    const error = vi.spyOn(toast, "error");
    for (let i = 0; i < MAX_PINNED_SESSION_LINKS; i++) {
      pinSessionLink("conv-1", {
        kind: "url",
        target: `https://example.com/${i}`,
        label: `link ${i}`,
      });
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>
            {"[dashboard](http://localhost:3000/)"}
          </FilePathAwareMessageResponse>
          <ComposerSessionLinksMenu conversationId="conv-1" />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Pin dashboard" }));
    expect(error).toHaveBeenCalledWith("Unpin a link to pin another (8 at most).");
    expect(screen.getByRole("button", { name: "Pin dashboard" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await user.click(screen.getByRole("button", { name: "Session links" }));
    expect(
      within(screen.getByRole("dialog", { name: "Session links" })).getAllByRole("link"),
    ).toHaveLength(8);
    error.mockRestore();
  });
});

const DASHBOARD = { kind: "url" as const, target: "http://localhost:3000/", label: "dashboard" };

/** What each conversation has stored, read the way the app reads it. */
function StoredPins({ conversationId }: { conversationId: string }) {
  const pins = usePinnedSessionLinks(conversationId);
  return (
    <output aria-label={`pins of ${conversationId}`}>{pins.map((p) => p.target).join(" ")}</output>
  );
}
const stored = (conversationId: string) =>
  screen.getByRole("status", { name: `pins of ${conversationId}` }).textContent;

function renderLinks({
  displayed,
  withViewer = true,
  scoped,
  markdown = "[dashboard](http://localhost:3000/)",
}: {
  /** The transcript's conversation; omitted means the links are not in a transcript. */
  displayed?: string | null;
  /** Whether a file viewer names conv-1, as the app shell does for the route's conversation. */
  withViewer?: boolean;
  scoped?: string;
  markdown?: string;
}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  let links = <FilePathAwareMessageResponse>{markdown}</FilePathAwareMessageResponse>;
  if (displayed !== undefined)
    links = (
      <DisplayedTranscriptContext.Provider value={displayed}>
        {links}
      </DisplayedTranscriptContext.Provider>
    );
  if (scoped !== undefined)
    links = (
      <ConversationScopeContext.Provider value={scoped}>{links}</ConversationScopeContext.Provider>
    );
  if (withViewer)
    links = <FileViewerContext.Provider value={viewer}>{links}</FileViewerContext.Provider>;
  return render(
    <QueryClientProvider client={client}>
      {links}
      <StoredPins conversationId="conv-1" />
      <StoredPins conversationId="conv-2" />
    </QueryClientProvider>,
  );
}

describe("a link's pin while the viewer still names the previous conversation", () => {
  it("pins in the conversation whose transcript shows the link", async () => {
    const user = userEvent.setup();
    pinSessionLink("conv-1", DASHBOARD);
    renderLinks({ displayed: "conv-2" });
    // conv-1's pin must not show as this transcript's.
    const pin = screen.getByRole("button", { name: "Pin dashboard" });
    expect(pin).toHaveAttribute("aria-pressed", "false");
    await user.click(pin);
    expect(screen.getByRole("button", { name: "Unpin dashboard" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(stored("conv-2")).toBe(DASHBOARD.target);
    expect(stored("conv-1")).toBe(DASHBOARD.target);
  });

  it("unpins from the conversation whose transcript shows the link", async () => {
    const user = userEvent.setup();
    pinSessionLink("conv-2", DASHBOARD);
    renderLinks({ displayed: "conv-2" });
    const unpin = screen.getByRole("button", { name: "Unpin dashboard" });
    expect(unpin).toHaveAttribute("aria-pressed", "true");
    await user.click(unpin);
    expect(screen.getByRole("button", { name: "Pin dashboard" })).toBeVisible();
    expect(stored("conv-2")).toBe("");
    expect(stored("conv-1")).toBe("");
  });

  it("leaves the previous conversation's pin alone when the same link is unpinned here", async () => {
    const user = userEvent.setup();
    pinSessionLink("conv-1", DASHBOARD);
    pinSessionLink("conv-2", DASHBOARD);
    renderLinks({ displayed: "conv-2" });
    await user.click(screen.getByRole("button", { name: "Unpin dashboard" }));
    expect(stored("conv-2")).toBe("");
    expect(stored("conv-1")).toBe(DASHBOARD.target);
  });

  it("keeps every copy of one link on the transcript's conversation", async () => {
    const user = userEvent.setup();
    pinSessionLink("conv-1", DASHBOARD);
    renderLinks({
      displayed: "conv-2",
      markdown: "[dashboard](http://localhost:3000/) and again [dashboard](http://localhost:3000/)",
    });
    const pins = screen.getAllByRole("button", { name: "Pin dashboard" });
    expect(pins).toHaveLength(2);
    await user.click(pins[1]!);
    expect(screen.getAllByRole("button", { name: "Unpin dashboard" })).toHaveLength(2);
    expect(stored("conv-2")).toBe(DASHBOARD.target);
    expect(stored("conv-1")).toBe(DASHBOARD.target);
  });

  it("offers no pin in a transcript that has no conversation", () => {
    renderLinks({ displayed: null });
    expect(screen.getByRole("link", { name: "dashboard" })).toBeVisible();
    expect(screen.queryByTestId("chat-link-pin")).toBeNull();
  });

  it("names its conversation to the links of the main transcript", async () => {
    const user = userEvent.setup();
    const previous = useChatStore.getState();
    pinSessionLink("conv-1", DASHBOARD);
    useChatStore.setState({
      conversationId: "conv-2",
      blocks: [
        {
          type: "text_done",
          ctx: { agent: null, depth: 0, turn: 1, timestamp: 0, responseId: "r1", itemId: "a1" },
          fullText: "[dashboard](http://localhost:3000/)",
          hasCodeBlocks: false,
        },
      ],
      sessionStatus: "idle",
      loadingConversation: false,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    try {
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <FileViewerContext.Provider value={viewer}>
              <Transcript
                setConversationEl={() => {}}
                containerEl={null}
                scroller={null}
                setScroller={() => {}}
                sendScrollNonce={0}
                hasMoreHistory={false}
                loadingMoreHistory={false}
                isMobileViewport={false}
                showsWorking={false}
                agentsError={null}
                sandboxLaunching={false}
                spacerMeasureRef={{ current: null }}
              />
            </FileViewerContext.Provider>
          </MemoryRouter>
          <StoredPins conversationId="conv-1" />
          <StoredPins conversationId="conv-2" />
        </QueryClientProvider>,
      );
      await user.click(await screen.findByRole("button", { name: "Pin dashboard" }));
      expect(stored("conv-2")).toBe(DASHBOARD.target);
      expect(stored("conv-1")).toBe(DASHBOARD.target);
    } finally {
      act(() => useChatStore.setState(previous));
    }
  });
});

describe("a link's pin outside the main transcript", () => {
  it("uses the viewer's conversation when the link is not in a transcript", async () => {
    const user = userEvent.setup();
    renderLinks({});
    await user.click(screen.getByRole("button", { name: "Pin dashboard" }));
    expect(stored("conv-1")).toBe(DASHBOARD.target);
    expect(stored("conv-2")).toBe("");
  });

  it("uses the viewer's conversation in a side chat or grid pane", async () => {
    const user = userEvent.setup();
    renderLinks({ scoped: "conv-2" });
    await user.click(screen.getByRole("button", { name: "Pin dashboard" }));
    expect(stored("conv-1")).toBe(DASHBOARD.target);
    expect(stored("conv-2")).toBe("");
  });

  it("offers no pin without a viewer or a transcript", () => {
    renderLinks({ withViewer: false });
    expect(screen.getByRole("link", { name: "dashboard" })).toBeVisible();
    expect(screen.queryByTestId("chat-link-pin")).toBeNull();
  });
});
