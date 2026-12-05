import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { ModelUsage } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";
import { SessionCostButton, SessionOverview } from "./SessionOverview";

vi.mock("./SessionOverviewSubagents", () => ({ SessionOverviewSubagents: () => null }));

beforeEach(() => {
  useChatStore.setState({
    sessionCostUsd: null,
    sessionRoutingSavings: null,
    sessionUsageByModel: null,
    loadingConversation: false,
    sessionUsageLoading: false,
  });
});

afterEach(cleanup);

function modelUsage(totalTokens: number | null, totalCostUsd: number | null): ModelUsage {
  return {
    inputTokens: null,
    outputTokens: null,
    totalTokens,
    cacheReadInputTokens: null,
    cacheCreationInputTokens: null,
    totalCostUsd,
  };
}

describe("SessionOverview", () => {
  it.each([false, true])("shows an estimate with an honest extra-cost state (%s)", (extra) => {
    useChatStore.setState({
      sessionRoutingSavings: {
        status: "ready",
        revision: "generation:1",
        actualCostUsd: extra ? 1.5 : 0.5,
        baselineCostUsd: 1,
        savedUsd: extra ? -0.5 : 0.5,
        percent: extra ? -50 : 50,
        expiresAt: Date.now() + 60000,
      },
    });
    render(<SessionOverview onClose={() => {}} />);
    expect(screen.getByText(extra ? "Est. extra cost" : "Est. saved")).toBeVisible();
    expect(screen.getByText("$0.50 (50%)")).toBeVisible();
    expect(screen.getByText(/Same recorded tokens/)).toBeVisible();
  });

  it("removes an expired estimate without needing a later server event", () => {
    vi.useFakeTimers();
    try {
      useChatStore.setState({
        sessionRoutingSavings: {
          status: "ready",
          revision: "generation:1",
          actualCostUsd: 0.5,
          baselineCostUsd: 1,
          savedUsd: 0.5,
          percent: 50,
          expiresAt: Date.now() + 1000,
        },
      });
      render(<SessionOverview onClose={() => {}} />);
      expect(screen.getByText("Est. saved")).toBeVisible();
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.queryByText("Est. saved")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    [{ loadingConversation: true }, null, null],
    [{ sessionUsageLoading: true }, null, null],
    [{}, "Unavailable", "—"],
    [{ sessionCostUsd: 0, sessionUsageLoading: true }, "$0.00", "$0.00"],
  ])("separates loading, unavailable and known costs (%o)", (state, overviewText, chipText) => {
    useChatStore.setState(state);
    render(
      <>
        <SessionOverview onClose={() => {}} />
        <SessionCostButton docked open onOpenChange={() => {}} />
      </>,
      { wrapper: TooltipProvider },
    );

    for (const [element, text] of [
      [screen.getByTestId("session-overview-cost"), overviewText],
      [screen.getByTestId("header-session-cost"), chipText],
    ] as const) {
      if (text === null) expect(within(element).getByLabelText("Loading cost")).toBeTruthy();
      else expect(element).toHaveTextContent(text);
    }
  });

  it("lists each model's cost and totals tokens only when every model counts them", () => {
    useChatStore.setState({
      sessionCostUsd: 0.42,
      sessionUsageByModel: { "model-a": modelUsage(500, null), "model-b": modelUsage(1000, 0.42) },
    });
    const onClose = vi.fn();
    render(<SessionOverview onClose={onClose} />);
    const rowTexts = () =>
      [...document.querySelector("[data-slot=card-content]")!.children].map(
        (row) => row.textContent,
      );

    // An unpriced model keeps its row with an empty value.
    expect(rowTexts()).toEqual(["Session cost$0.42", "model-b$0.42", "model-a", "Tokens1.5K"]);

    act(() =>
      useChatStore.setState({
        sessionUsageByModel: {
          "model-a": modelUsage(null, 0.1),
          "model-b": modelUsage(1000, 0.42),
        },
      }),
    );
    expect(rowTexts()).toEqual(["Session cost$0.42", "model-b$0.42", "model-a$0.10"]);

    fireEvent.click(screen.getByRole("button", { name: "Hide session overview" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it.each([true, false])("toggles from the header chip (docked=%s)", (docked) => {
    const onOpenChange = vi.fn();
    const button = (open: boolean) => (
      <SessionCostButton docked={docked} open={open} onOpenChange={onOpenChange}>
        overview card
      </SessionCostButton>
    );
    const { rerender } = render(button(false), { wrapper: TooltipProvider });
    const chip = () => screen.getByTestId("header-session-cost");
    expect(chip()).not.toHaveAttribute("title");

    fireEvent.click(chip());
    expect(onOpenChange).toHaveBeenCalledExactlyOnceWith(true);

    rerender(button(true));
    expect(chip()).toHaveAttribute("aria-expanded", "true");
    const popover = screen.queryByRole("dialog", { name: "Session overview" });
    if (docked) {
      expect(popover).toBeNull();
      expect(chip()).not.toHaveAttribute("aria-haspopup");
      expect(chip()).not.toHaveAttribute("aria-controls");
    } else {
      expect(popover).toHaveTextContent("overview card");
      expect(chip()).toHaveAttribute("aria-haspopup", "dialog");
      expect(chip()).toHaveAttribute("aria-controls", popover!.id);
    }

    fireEvent.click(chip());
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
    expect(onOpenChange).toHaveBeenCalledTimes(2);
  });

  it("closes the popover on Escape and returns focus to the chip", async () => {
    const onOpenChange = vi.fn();
    const button = (open: boolean) => (
      <SessionCostButton docked={false} open={open} onOpenChange={onOpenChange}>
        <button type="button">Hide session overview</button>
      </SessionCostButton>
    );
    const { rerender } = render(button(true), { wrapper: TooltipProvider });
    const popover = screen.getByRole("dialog", { name: "Session overview" });

    fireEvent.keyDown(popover, { key: "Escape" });
    expect(onOpenChange).toHaveBeenCalledExactlyOnceWith(false);

    rerender(button(false));
    expect(screen.queryByRole("dialog")).toBeNull();
    const chip = screen.getByTestId("header-session-cost");
    expect(chip).toHaveAttribute("aria-expanded", "false");
    // Radix restores focus after the content unmounts.
    await waitFor(() => expect(chip).toHaveFocus());

    // A pointer press outside the open popover closes it too.
    rerender(button(true));
    const reopened = screen.getByRole("dialog", { name: "Session overview" });
    // Radix listens for outside presses a tick after mounting, then dismisses on the click.
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        }),
    );
    fireEvent.pointerDown(document.body);
    fireEvent.click(document.body);
    expect(onOpenChange).toHaveBeenCalledTimes(2);
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
    expect(reopened).toBeInTheDocument();
  });

  it("keeps the chip focused when the placement changes", () => {
    const button = (docked: boolean) => (
      <SessionCostButton docked={docked} open={false} onOpenChange={() => {}} />
    );
    const { rerender } = render(button(true), { wrapper: TooltipProvider });
    screen.getByTestId("header-session-cost").focus();

    rerender(button(false));
    expect(screen.getByTestId("header-session-cost")).toHaveFocus();
    rerender(button(true));
    expect(screen.getByTestId("header-session-cost")).toHaveFocus();
  });
});
