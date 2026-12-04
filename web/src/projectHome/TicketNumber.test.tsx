import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { TicketNumberLabel, TicketNumberLink } from "./TicketNumber";

afterEach(cleanup);

function Location() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

function renderLink(props: { expanded: boolean; onOpenPage?: () => void }) {
  render(
    <TooltipProvider>
      <MemoryRouter initialEntries={["/projects/p"]}>
        <Routes>
          <Route path="*" element={<TicketNumberLink number={412} {...props} />} />
        </Routes>
        <Location />
      </MemoryRouter>
    </TooltipProvider>,
  );
  return screen.getByTestId("ticket-number-link");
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

  it("opens the ticket on its own page in place, keeping the short link for new tabs", () => {
    const onOpenPage = vi.fn();
    const link = renderLink({ expanded: false, onOpenPage });
    expect(link).toHaveAttribute("href", "/tickets/T-412");
    expect(link).toHaveAccessibleName("Open T-412 on its own page");

    fireEvent.click(link);
    expect(onOpenPage).toHaveBeenCalledOnce();
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/p");

    // A modified click is the browser's, such as opening a new tab.
    fireEvent.click(link, { metaKey: true });
    expect(onOpenPage).toHaveBeenCalledOnce();
  });

  it("does nothing more once the ticket fills its page", () => {
    const onOpenPage = vi.fn();
    const link = renderLink({ expanded: true, onOpenPage });
    expect(link).toHaveAccessibleName("T-412");
    fireEvent.click(link);
    expect(onOpenPage).not.toHaveBeenCalled();
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/p");
  });

  it("follows the short link where the ticket can't expand in place", () => {
    fireEvent.click(renderLink({ expanded: false }));
    expect(screen.getByTestId("location")).toHaveTextContent("/tickets/T-412");
  });
});
