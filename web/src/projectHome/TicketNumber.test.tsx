import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { copyRichText } from "@/lib/clipboard";
import type * as ClipboardModule from "@/lib/clipboard";
import { TicketNumberCopy, TicketNumberLabel, ticketNumberClipboard } from "./TicketNumber";

vi.mock("@/lib/clipboard", async (importOriginal) => ({
  ...(await importOriginal<typeof ClipboardModule>()),
  copyRichText: vi.fn(async () => {}),
}));

afterEach(() => {
  cleanup();
  vi.mocked(copyRichText).mockReset();
  vi.mocked(copyRichText).mockResolvedValue(undefined);
});

function Location() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

function renderCopy() {
  render(
    <TooltipProvider>
      <MemoryRouter initialEntries={["/projects/p"]}>
        <TicketNumberCopy number={412} />
        <Location />
      </MemoryRouter>
    </TooltipProvider>,
  );
  return screen.getByRole("button", { name: "Copy T-412" });
}

describe("TicketNumber", () => {
  it("shows a card's number as plain text, and nothing for a ticket without one", () => {
    const { container } = render(<TicketNumberLabel number={10398} />);
    expect(screen.getByTestId("ticket-number")).toHaveTextContent("T-10398");
    expect(container.querySelector("a")).toBeNull();
    cleanup();
    const empty = render(<TicketNumberLabel number={null} />);
    expect(empty.container).toBeEmptyDOMElement();
  });

  it("copies the open ticket's number as a link instead of navigating", async () => {
    const button = renderCopy();
    expect(button).toHaveTextContent(/^T-412$/);
    await act(async () => fireEvent.click(button));
    expect(copyRichText).toHaveBeenCalledOnce();
    const payload = vi.mocked(copyRichText).mock.calls[0][0];
    expect(payload.text).toBe("T-412");
    expect(payload.html).toMatch(/^<a href="[^"]*\/tickets\/T-412">T-412<\/a>$/);
    expect(screen.getByText("Copied")).toBeVisible();
    // It no longer goes anywhere.
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/p");
  });

  it("offers the link to copy by hand when the browser blocks the clipboard", async () => {
    vi.mocked(copyRichText).mockRejectedValue(new Error("Clipboard API not available"));
    const button = renderCopy();
    await act(async () => fireEvent.click(button));
    expect(screen.getByTestId("ticket-number-copy-fallback")).toHaveTextContent(
      /\/tickets\/T-412$/,
    );
  });

  it("escapes what it puts in the copied HTML", () => {
    expect(ticketNumberClipboard(7, 'https://example.com/t?a=1&b="2"')).toEqual({
      html: '<a href="https://example.com/t?a=1&amp;b=&quot;2&quot;">T-7</a>',
      text: "T-7",
    });
  });
});
