import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/sessionsApi";
import { TicketLinkPage } from "./TicketLinkPage";

const findTicketByNumber = vi.hoisted(() => vi.fn());
vi.mock(import("@/lib/projectTicketsApi"), async (importOriginal) => ({
  ...(await importOriginal()),
  findTicketByNumber,
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function Landed() {
  const location = useLocation();
  return (
    <output data-testid="landed">
      {`${location.pathname}${location.search} ${JSON.stringify(location.state)}`}
    </output>
  );
}

function renderLink(ref: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/tickets/${ref}`]}>
        <Routes>
          <Route path="/tickets/:ticketRef" element={<TicketLinkPage />} />
          <Route path="/projects/:projectName" element={<Landed />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("TicketLinkPage", () => {
  it("opens the numbered ticket on its own page in its project", async () => {
    findTicketByNumber.mockResolvedValue({ id: "tkt1", project_id: "proj1", number: 412 });
    renderLink("T-412");
    expect(await screen.findByTestId("landed")).toHaveTextContent(
      '/projects/proj1?ticket=tkt1 {"openTicketPage":true}',
    );
    expect(findTicketByNumber).toHaveBeenCalledWith(412);
  });

  it("says a number is missing the same way whether it's unused or unreadable", async () => {
    findTicketByNumber.mockRejectedValue(new ApiError("Ticket not found", 404, "not_found"));
    renderLink("412");
    expect(await screen.findByRole("alert")).toHaveTextContent("No ticket T-412");
  });

  it("doesn't look up something that isn't a ticket number", () => {
    renderLink("not-a-number");
    expect(screen.getByRole("alert")).toHaveTextContent("No ticket not-a-number");
    expect(findTicketByNumber).not.toHaveBeenCalled();
  });

  it("offers a retry when the lookup fails for another reason", async () => {
    findTicketByNumber.mockRejectedValue(new ApiError("Server error", 500, null));
    renderLink("T-7");
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't open T-7");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
