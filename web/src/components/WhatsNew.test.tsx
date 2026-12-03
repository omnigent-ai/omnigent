import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import { parseEntries, WHATS_NEW_LAST_SEEN_KEY } from "@/whatsNew/whatsNew";
import { loadWhatsNew, openWhatsNew, WhatsNew, WhatsNewSidebarCard } from "./WhatsNew";

const today = new Date().toISOString().slice(0, 10);
const entries = parseEntries({
  [`./entries/${today}.md`]: "# Fresh things\n\n- **Shiny.** It works.",
});

function renderWhatsNew() {
  return render(
    <>
      <WhatsNewSidebarCard />
      <WhatsNew />
    </>,
  );
}

describe("WhatsNew", () => {
  beforeEach(() => {
    window.localStorage.clear();
    loadWhatsNew(entries);
  });

  it("shows the newest headline on the sidebar card and opens the notes", () => {
    renderWhatsNew();
    const card = screen.getByTestId("whats-new-card");
    expect(card).toHaveTextContent("Fresh things");
    fireEvent.click(screen.getByText("Fresh things"));
    expect(screen.getByRole("dialog")).toHaveTextContent("It works.");
    expect(screen.queryByTestId("whats-new-card")).toBeNull();
    expect(screen.queryByTestId("whats-new")).toBeNull();
    expect(window.localStorage.getItem(WHATS_NEW_LAST_SEEN_KEY)).toBe(today);
  });

  it("dismisses without opening and stays hidden on the next load", () => {
    const { unmount } = renderWhatsNew();
    fireEvent.click(screen.getAllByRole("button", { name: "Dismiss What's new" })[0]);
    expect(screen.queryByTestId("whats-new-card")).toBeNull();
    expect(screen.queryByTestId("whats-new")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    unmount();
    loadWhatsNew(entries);
    renderWhatsNew();
    expect(screen.queryByTestId("whats-new-card")).toBeNull();
  });

  it("reopens the notes after they were dismissed", () => {
    window.localStorage.setItem(WHATS_NEW_LAST_SEEN_KEY, today);
    loadWhatsNew(entries);
    renderWhatsNew();
    expect(screen.queryByTestId("whats-new-card")).toBeNull();
    act(() => openWhatsNew());
    expect(screen.getByRole("dialog")).toHaveTextContent("Fresh things");
  });

  it("shows only the sidebar card, on phones too, with nothing floating over the page", () => {
    renderWhatsNew();
    const card = screen.getByTestId("whats-new-card");
    // The phone's menu holds the sidebar, so the card isn't hidden at narrow widths.
    expect(card.className).not.toMatch(/(^| )max-md:hidden/);
    expect(screen.queryByTestId("whats-new")).toBeNull();
    expect(screen.getAllByRole("status")).toEqual([card]);
  });

  it("shows nothing when the shell doesn't mount the notes", () => {
    render(<WhatsNewSidebarCard />);
    expect(screen.queryByTestId("whats-new-card")).toBeNull();
  });
});
