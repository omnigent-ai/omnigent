import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useApprovalPromptOnScreen, useApproveHotkey } from "@/hooks/useApproveHotkey";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { getSessionContextBreakdown, type SessionContextBreakdown } from "@/lib/sessionsApi";
import type { AnyBlock } from "@/lib/blocks";
import { useChatStore } from "@/store/chatStore";
import { ComposerContextRing } from "./ComposerContextRing";
import { ComposerContextTray, useComposerContextTray } from "./ComposerContextTray";

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  getSessionContextBreakdown: vi.fn(),
}));

function breakdownWithHistory(
  historyTokens: number,
  contextWindow = 200_000,
): SessionContextBreakdown {
  return {
    measured: { totalTokens: 50_000, contextWindow },
    categories: [
      {
        kind: "history",
        tokens: historyTokens,
        source: "estimated",
        origin: "server",
        count: 12,
        detail: "12 messages and tool calls",
      },
      {
        kind: "free",
        tokens: contextWindow - 50_000,
        source: "measured",
        origin: "server",
        count: null,
        detail: null,
      },
    ],
    estimatesExceedMeasured: false,
    attachments: [],
    bytesPerToken: 4,
    failedAttempt: null,
  };
}

const BREAKDOWN = breakdownWithHistory(40_000);

/** The ring and its tray wired the way the chat composer wires them. */
function RingWithTray({
  turnActive = false,
  tokensUsed = 50_000,
  contextWindow = 200_000,
}: {
  turnActive?: boolean;
  tokensUsed?: number;
  contextWindow?: number;
}) {
  const tray = useComposerContextTray("conv_1");
  return (
    <div>
      <button type="button">Elsewhere</button>
      <ComposerContextRing
        contextWindow={contextWindow}
        tokensUsed={tokensUsed}
        onToggleBreakdown={tray.toggle}
        breakdownOpen={tray.open}
        triggerRef={tray.ringRef}
      />
      <div className="relative">
        {tray.open && (
          <ComposerContextTray
            sessionId="conv_1"
            turnActive={turnActive}
            contextWindow={contextWindow}
            tokensUsed={tokensUsed}
            anchorRef={tray.ringRef}
            onClose={tray.close}
          />
        )}
      </div>
    </div>
  );
}

function renderTray() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (props: Parameters<typeof RingWithTray>[0] = {}) => (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <RingWithTray {...props} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const view = render(tree());
  return {
    ...view,
    rerenderWith: (props: Parameters<typeof RingWithTray>[0]) => view.rerender(tree(props)),
  };
}

const trayRegion = () => screen.findByRole("region", { name: "Context usage" });

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChatStore.setState({ conversationId: null, blocks: [] });
  vi.mocked(getSessionContextBreakdown).mockReset();
});

describe("ComposerContextTray", () => {
  it("opens from a click on the ring and fetches only once open", async () => {
    vi.mocked(getSessionContextBreakdown).mockResolvedValue(BREAKDOWN);
    const user = userEvent.setup();
    renderTray();
    expect(getSessionContextBreakdown).not.toHaveBeenCalled();

    await user.click(screen.getByTestId("composer-context-ring"));

    const tray = await trayRegion();
    expect(tray).toHaveAttribute("id", "composer-context-tray");
    expect(within(tray).getByText("25% full")).toBeInTheDocument();
    expect(await within(tray).findByTestId("context-row-history")).toHaveTextContent("~40K");
    expect(getSessionContextBreakdown).toHaveBeenCalledWith("conv_1", expect.anything());
    expect(screen.queryByText("25% context used")).not.toBeInTheDocument();
  });

  it("opens from the hover card's headline link", async () => {
    vi.mocked(getSessionContextBreakdown).mockResolvedValue(BREAKDOWN);
    const user = userEvent.setup();
    renderTray();

    const ring = screen.getByTestId("composer-context-ring");
    await user.hover(ring);
    await user.click(await screen.findByRole("button", { name: "25% context used" }));

    expect(await trayRegion()).toBeInTheDocument();
    // Focus stays with the ring as the card goes, so Escape still closes the tray.
    expect(ring).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("region", { name: "Context usage" })).not.toBeInTheDocument();
  });

  it("does not pop the hover card back up when a closing tray returns focus", async () => {
    vi.mocked(getSessionContextBreakdown).mockResolvedValue(BREAKDOWN);
    const user = userEvent.setup();
    renderTray();
    const ring = screen.getByTestId("composer-context-ring");
    await user.click(ring);
    await user.click(await screen.findByRole("button", { name: "Close context usage" }));
    expect(ring).toHaveFocus();

    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 450);
      });
    });
    expect(screen.queryByText("25% context used")).not.toBeInTheDocument();
    // An outside click closes without handing focus back, so keyboard focus later still opens it.
    await user.click(ring);
    await trayRegion();
    await user.tab();
    expect(screen.getByRole("button", { name: "Close context usage" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Elsewhere" }));
    await user.tab();
    expect(ring).toHaveFocus();
    expect(await screen.findByRole("button", { name: "25% context used" })).toBeInTheDocument();
    await user.tab({ shift: true });
    // Moving focus away and back opens it as usual.
    await user.tab({ shift: true });
    await user.tab();
    expect(await screen.findByRole("button", { name: "25% context used" })).toBeInTheDocument();
  });

  it.each([
    ["Escape", (user: ReturnType<typeof userEvent.setup>) => user.keyboard("{Escape}")],
    [
      "the collapse control",
      (user: ReturnType<typeof userEvent.setup>) =>
        user.click(screen.getByRole("button", { name: "Close context usage" })),
    ],
  ])("closes on %s and hands focus back to the ring", async (_name, close) => {
    vi.mocked(getSessionContextBreakdown).mockResolvedValue(BREAKDOWN);
    const user = userEvent.setup();
    renderTray();
    const ring = screen.getByTestId("composer-context-ring");
    await user.click(ring);
    await trayRegion();
    // Tab reaches the tray's controls from the ring.
    await user.tab();
    expect(screen.getByRole("button", { name: "Close context usage" })).toHaveFocus();

    await close(user);

    expect(screen.queryByRole("region", { name: "Context usage" })).not.toBeInTheDocument();
    expect(ring).toHaveFocus();
    expect(ring).toHaveAttribute("aria-expanded", "false");
  });

  it.each(["ring", "collapse control"])(
    "closes from the %s without declining a visible approval",
    async (focusTarget) => {
      vi.mocked(getSessionContextBreakdown).mockResolvedValue(BREAKDOWN);
      useChatStore.setState({
        blocks: [
          {
            type: "elicitation",
            ctx: {
              agent: null,
              depth: 0,
              turn: 0,
              timestamp: 0,
              responseId: "resp_1",
              itemId: null,
            },
            elicitationId: "approval_1",
            targetSessionId: null,
            message: "Allow this action?",
            phase: "tool_call",
            policyName: "confirm-action",
            contentPreview: "{}",
            requestedSchema: {},
            url: null,
            status: "pending",
            response: null,
          },
        ],
      });
      const submitApproval = vi
        .spyOn(useChatStore.getState(), "submitApproval")
        .mockResolvedValue();
      renderHook(() => {
        useApproveHotkey();
        useApprovalPromptOnScreen("approval_1", true);
      });
      const user = userEvent.setup();
      renderTray();
      const ring = screen.getByTestId("composer-context-ring");
      await user.click(ring);
      await trayRegion();
      if (focusTarget === "collapse control") await user.tab();
      expect(
        focusTarget === "ring" ? ring : screen.getByRole("button", { name: "Close context usage" }),
      ).toHaveFocus();

      await user.keyboard("{Escape}");

      expect(screen.queryByRole("region", { name: "Context usage" })).not.toBeInTheDocument();
      expect(ring).toHaveFocus();
      expect(submitApproval).not.toHaveBeenCalled();
      act(() => {
        screen.getByRole("button", { name: "Elsewhere" }).focus();
      });
      await user.keyboard("{Escape}");
      expect(submitApproval).toHaveBeenCalledWith("approval_1", "decline");
    },
  );

  it("closes on a click outside it, and a second ring click toggles it shut", async () => {
    vi.mocked(getSessionContextBreakdown).mockResolvedValue(BREAKDOWN);
    const user = userEvent.setup();
    renderTray();
    const ring = screen.getByTestId("composer-context-ring");

    await user.click(ring);
    const tray = await trayRegion();
    // Clicks inside the tray keep it open.
    await user.click(within(tray).getByText("25% full"));
    expect(tray).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Elsewhere" }));
    expect(screen.queryByRole("region", { name: "Context usage" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Elsewhere" })).toHaveFocus();

    await user.click(ring);
    await trayRegion();
    await user.click(ring);
    expect(screen.queryByRole("region", { name: "Context usage" })).not.toBeInTheDocument();
  });

  it("refreshes an open tray at turn boundaries and on a new total or window only", async () => {
    vi.mocked(getSessionContextBreakdown)
      .mockResolvedValueOnce(BREAKDOWN)
      .mockResolvedValueOnce(breakdownWithHistory(45_000))
      .mockResolvedValueOnce(breakdownWithHistory(60_000))
      .mockResolvedValueOnce(breakdownWithHistory(60_000, 100_000))
      .mockResolvedValueOnce(breakdownWithHistory(61_000, 100_000))
      .mockResolvedValueOnce(breakdownWithHistory(62_000, 100_000))
      .mockResolvedValueOnce(breakdownWithHistory(63_000, 100_000))
      .mockReturnValueOnce(new Promise(() => {}));
    const entry = (itemId: string) => ({ ctx: { itemId } }) as unknown as AnyBlock;
    useChatStore.setState({ conversationId: "conv_1", blocks: [entry("msg_1")] });
    const user = userEvent.setup();
    const { rerenderWith } = renderTray();
    await user.click(screen.getByTestId("composer-context-ring"));
    const tray = await trayRegion();
    const history = () => within(tray).getByTestId("context-row-history");
    const free = () => within(tray).getByTestId("context-row-free");
    await waitFor(() => expect(history()).toHaveTextContent("~40K"));

    // A turn starting refetches once; entries streamed during it don't.
    rerenderWith({ turnActive: true });
    await waitFor(() => expect(history()).toHaveTextContent("~45K"));
    act(() => useChatStore.setState({ blocks: [entry("msg_1"), entry("msg_2")] }));
    await act(async () => {});
    expect(getSessionContextBreakdown).toHaveBeenCalledTimes(2);

    // Finishing the turn refetches, even with the same measured total.
    rerenderWith({ turnActive: false });
    await waitFor(() => expect(history()).toHaveTextContent("~60K"));

    // Transcript entries between turns leave the breakdown alone.
    act(() => useChatStore.setState({ blocks: [entry("msg_1"), entry("msg_2"), entry("msg_3")] }));
    rerenderWith({ turnActive: false });
    await act(async () => {});
    expect(getSessionContextBreakdown).toHaveBeenCalledTimes(3);
    expect(within(tray).getByText("25% full")).toBeInTheDocument();
    expect(free()).toHaveTextContent("150K");

    // A new window with the same total and no turn change refetches too.
    rerenderWith({ contextWindow: 100_000 });
    await waitFor(() => expect(within(tray).getByText("50% full")).toBeInTheDocument());
    expect(within(tray).getByText("50K / 100K tokens")).toBeInTheDocument();
    expect(free()).toHaveTextContent("50K");
    expect(free()).not.toHaveTextContent("150K");
    expect(getSessionContextBreakdown).toHaveBeenCalledTimes(4);

    // A new measured total fetches again, keeping the last figure until it lands.
    rerenderWith({ contextWindow: 100_000, tokensUsed: 51_000 });
    expect(history()).toHaveTextContent("~60K");
    await waitFor(() => expect(history()).toHaveTextContent("~61K"));
    expect(getSessionContextBreakdown).toHaveBeenCalledTimes(5);

    // A second turn with the same total never falls back to an earlier figure.
    rerenderWith({ contextWindow: 100_000, tokensUsed: 51_000, turnActive: true });
    expect(history()).toHaveTextContent("~61K");
    await waitFor(() => expect(history()).toHaveTextContent("~62K"));

    // Reopening shows the latest breakdown while it refreshes.
    rerenderWith({ contextWindow: 100_000, tokensUsed: 51_000 });
    await waitFor(() => expect(getSessionContextBreakdown).toHaveBeenCalledTimes(7));
    await user.keyboard("{Escape}");
    await user.click(screen.getByTestId("composer-context-ring"));
    const reopened = await trayRegion();
    // The refresh never settles here, so this is the cached latest figure.
    expect(within(reopened).getByTestId("context-row-history")).toHaveTextContent("~63K");
  });

  it("replaces a first answer still in flight with the one read after a turn boundary", async () => {
    let answerFirst: (value: SessionContextBreakdown) => void = () => {};
    vi.mocked(getSessionContextBreakdown)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerFirst = resolve;
        }),
      )
      .mockResolvedValueOnce(breakdownWithHistory(45_000));
    const user = userEvent.setup();
    const { rerenderWith } = renderTray();
    await user.click(screen.getByTestId("composer-context-ring"));
    const tray = await trayRegion();
    expect(within(tray).getByText("Estimating what fills the window…")).toBeInTheDocument();

    // The turn starts before the first answer lands; the measured figures are unchanged.
    rerenderWith({ turnActive: true });
    await waitFor(() => expect(getSessionContextBreakdown).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(within(tray).getByTestId("context-row-history")).toHaveTextContent("~45K"),
    );
    // The pre-boundary answer arriving late never overwrites it.
    await act(async () => answerFirst(BREAKDOWN));
    expect(within(tray).getByTestId("context-row-history")).toHaveTextContent("~45K");
  });
});
