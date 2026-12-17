import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { StreamBudgetBanner } from "./StreamBudgetBanner";
import { useChatStore } from "@/store/chatStore";

const BANNER_TEXT =
  "You have Omnigent open across a lot of browser tabs. If you experience any slowness, please close a few tabs.";

afterEach(() => {
  cleanup();
  useChatStore.setState({ streamBudgetExceeded: false, streamBudgetBannerDismissed: false });
});

describe("StreamBudgetBanner", () => {
  it("stays hidden while the tab is within budget", () => {
    useChatStore.setState({ streamBudgetExceeded: false, streamBudgetBannerDismissed: false });
    render(<StreamBudgetBanner />);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("warns that Omnigent is open in too many browser tabs when over budget", () => {
    useChatStore.setState({ streamBudgetExceeded: true, streamBudgetBannerDismissed: false });
    render(<StreamBudgetBanner />);
    expect(screen.getByRole("status").textContent).toBe(BANNER_TEXT);
    expect(screen.queryByText(/conversations open across your tabs/i)).toBeNull();
  });

  it("hides once dismissed and records the dismissal", () => {
    useChatStore.setState({ streamBudgetExceeded: true, streamBudgetBannerDismissed: false });
    render(<StreamBudgetBanner />);
    fireEvent.click(screen.getByRole("button", { name: /dismiss/i }));
    expect(useChatStore.getState().streamBudgetBannerDismissed).toBe(true);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
