import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as ticketsApi from "@/lib/projectTicketsApi";
import { BoardGroupMenu } from "./BoardGroupMenu";

const mocks = vi.hoisted(() => ({ isMobile: false }));

vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => mocks.isMobile }));
vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ticketsApi>()),
  listTicketLabelKeys: vi.fn(),
}));

function renderMenu(grouping: Parameters<typeof BoardGroupMenu>[0]["grouping"] = "none") {
  const onChange = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <BoardGroupMenu projectId="p" grouping={grouping} onChange={onChange} />
    </QueryClientProvider>,
  );
  return onChange;
}

beforeEach(() => {
  mocks.isMobile = false;
  vi.mocked(ticketsApi.listTicketLabelKeys).mockResolvedValue({
    data: [
      { key: "approved", value_count: 4 },
      { key: "epic", value_count: 3 },
      { key: "kind", value_count: 3 },
      { key: "needs-human", value_count: 2 },
      { key: "team", value_count: 2 },
    ],
    has_more: false,
  });
});

describe("BoardGroupMenu", () => {
  it("keeps its name on hover when a narrow toolbar hides the label", () => {
    renderMenu("kind");
    const trigger = screen.getByRole("button", { name: "Group: Kind" });
    expect(trigger).toHaveAttribute("title", "Group: Kind");
    expect(screen.getByText("Group: Kind")).toHaveClass("sm:@max-[72rem]/topbar:hidden");
  });

  it("lists a project's own label keys, filters them, and Enter picks the one match", async () => {
    mocks.isMobile = true;
    const onChange = renderMenu("label:team");
    expect(screen.getByRole("button", { name: "Group: team" })).toBeInTheDocument();
    fireEvent.pointerDown(screen.getByTestId("ticket-board-group"), { button: 0 });
    // The built-in options show none picked while a label groups the board.
    expect(screen.queryByRole("menuitemradio", { checked: true })).toBeNull();
    fireEvent.click(screen.getByTestId("ticket-board-group-label"));

    const search = screen.getByRole("textbox", { name: "Find a label" });
    const keys = await screen.findAllByRole("menuitemradio");
    // Workflow labels and the keys Assignee and Kind cover aren't offered.
    expect(keys.map((key) => key.textContent)).toEqual(["epic3", "team2"]);
    expect(screen.getByRole("menuitemradio", { name: /team/ })).toHaveAttribute(
      "aria-checked",
      "true",
    );

    fireEvent.change(search, { target: { value: "zz" } });
    expect(screen.getByText('No labels match "zz".')).toBeInTheDocument();
    fireEvent.change(search, { target: { value: "ep" } });
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitemradio")
        .map((key) => key.textContent),
    ).toEqual(["epic3"]);
    fireEvent.keyDown(search, { key: "Enter" });
    expect(onChange).toHaveBeenCalledWith("label:epic");
    expect(screen.queryByRole("menu")).toBeNull();
  });
});
