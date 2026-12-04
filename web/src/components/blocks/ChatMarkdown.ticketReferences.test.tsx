// Ticket numbers in project markdown link to their tickets and resolve only on click.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { showToast } from "@/components/ui/toast";
import type * as Toast from "@/components/ui/toast";
import type * as ProjectTicketsApi from "@/lib/projectTicketsApi";
import { findTicketByNumber } from "@/lib/projectTicketsApi";
import { ApiError } from "@/lib/sessionsApi";
import { TicketReferencesContext } from "@/lib/ticketReferences";
import { FilePathAwareMessageResponse, ProseMarkdown } from "./ChatMarkdown";

vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectTicketsApi>()),
  findTicketByNumber: vi.fn(),
}));

vi.mock("@/components/ui/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof Toast>()),
  showToast: vi.fn(),
}));

const TEXT = [
  "Blocked by T-856 and `T-12`, see https://example.com/tickets/T-99.",
  "",
  "```",
  "T-7",
  "```",
].join("\n");

beforeEach(() => {
  vi.mocked(findTicketByNumber).mockReset();
  vi.mocked(showToast).mockReset();
});

afterEach(cleanup);

function Location() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

function renderMarkdown({
  enabled = true,
  prose = false,
  at = "/c/conv-1",
}: { enabled?: boolean; prose?: boolean; at?: string } = {}) {
  const markdown = prose ? (
    <ProseMarkdown>{TEXT}</ProseMarkdown>
  ) : (
    <FilePathAwareMessageResponse mode="static">{TEXT}</FilePathAwareMessageResponse>
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[at]}>
        <TicketReferencesContext.Provider value={enabled}>
          <Routes>
            <Route path="*" element={markdown} />
          </Routes>
        </TicketReferencesContext.Provider>
        <Location />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const ticketLinks = () => screen.queryAllByTestId("ticket-reference");

it.each([
  ["a chat message", false],
  ["a ticket's text", true],
])("links ticket numbers in %s, but not in URLs or code blocks", (_where, prose) => {
  renderMarkdown({ prose });
  expect(ticketLinks().map((link) => [link.textContent, link.getAttribute("href")])).toEqual([
    ["T-856", "/tickets/T-856"],
    ["T-12", "/tickets/T-12"],
  ]);
  // Rendering looks nothing up.
  expect(findTicketByNumber).not.toHaveBeenCalled();
});

it("leaves ticket numbers as text outside a project", () => {
  renderMarkdown({ enabled: false });
  expect(ticketLinks()).toEqual([]);
  expect(screen.getByText(/Blocked by T-856/)).toBeInTheDocument();
});

it("opens the ticket in its project's panel on click", async () => {
  vi.mocked(findTicketByNumber).mockResolvedValue({ id: "t856", project_id: "p2", number: 856 });
  renderMarkdown();
  fireEvent.click(screen.getByRole("link", { name: "Open ticket T-856" }));
  await vi.waitFor(() =>
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/p2?ticket=t856"),
  );
  expect(findTicketByNumber).toHaveBeenCalledWith(856);
});

it("keeps the project page's tab when the ticket is in that project", async () => {
  vi.mocked(findTicketByNumber).mockResolvedValue({ id: "t856", project_id: "p2", number: 856 });
  renderMarkdown({ prose: true, at: "/projects/p2?tab=summary&ticket=t1" });
  fireEvent.click(screen.getByRole("link", { name: "Open ticket T-856" }));
  await vi.waitFor(() =>
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/projects/p2?tab=summary&ticket=t856",
    ),
  );
});

it("says so when no ticket the viewer can open has that number", async () => {
  vi.mocked(findTicketByNumber).mockRejectedValue(new ApiError("Not found", 404, null));
  renderMarkdown();
  fireEvent.click(screen.getByRole("link", { name: "Open ticket T-12" }));
  await vi.waitFor(() =>
    expect(showToast).toHaveBeenCalledWith("No ticket T-12 that you can open"),
  );
  expect(screen.getByTestId("location")).toHaveTextContent("/c/conv-1");
});

it("leaves a modified click to the browser", () => {
  renderMarkdown();
  const link = screen.getByRole("link", { name: "Open ticket T-856" });
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, metaKey: true });
  link.dispatchEvent(event);
  expect(event.defaultPrevented).toBe(false);
  expect(findTicketByNumber).not.toHaveBeenCalled();
});
