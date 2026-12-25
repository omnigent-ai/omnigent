// Guards the panel's Back across pushes and replaces, which must not reach a host's navigation.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { reactRouterRouting, RoutingProvider } from "@/lib/routing";
import { PROJECT_PANEL_SESSION_PARAM, previousPanelSession } from "./projectHomeNavigation";
import { usePreviousPanelSession } from "./usePreviousPanelSession";

afterEach(cleanup);

function Panel() {
  const location = useLocation();
  const navigate = useNavigate();
  const shown = new URLSearchParams(location.search).get(PROJECT_PANEL_SESSION_PARAM);
  const previous = usePreviousPanelSession(shown);
  return (
    <>
      <output>{`${previous ?? "none"}, noted ${previousPanelSession(location.state) ?? "none"}`}</output>
      <button type="button" onClick={() => navigate("?session=designer-1")}>
        Open Designer
      </button>
      {/* Another replace, such as the board adding saved filters, may not keep the note. */}
      <button
        type="button"
        onClick={() => navigate(`${location.search}&needs=input`, { replace: true })}
      >
        Filter
      </button>
      <button type="button" onClick={() => navigate("?session=builder-1", { replace: true })}>
        Swap to Builder
      </button>
    </>
  );
}

it("notes the chat a push moved from, keeps it through a replace of that chat, without the host's navigation", () => {
  const hostNavigate = vi.fn();
  render(
    <MemoryRouter initialEntries={["/projects/Payments?session=lead-1"]}>
      <RoutingProvider value={{ ...reactRouterRouting, useNavigate: () => hostNavigate }}>
        <Panel />
      </RoutingProvider>
    </MemoryRouter>,
  );
  expect(screen.getByRole("status")).toHaveTextContent("none, noted none");
  fireEvent.click(screen.getByRole("button", { name: "Open Designer" }));
  expect(screen.getByRole("status")).toHaveTextContent("lead-1, noted lead-1");
  // A replace keeps the entry's place in history, so Back from it still lands on the Lead.
  fireEvent.click(screen.getByRole("button", { name: "Filter" }));
  expect(screen.getByRole("status")).toHaveTextContent("lead-1, noted lead-1");
  // A replace that swaps the chat notes nothing.
  fireEvent.click(screen.getByRole("button", { name: "Swap to Builder" }));
  expect(screen.getByRole("status")).toHaveTextContent("none, noted none");
  expect(hostNavigate).not.toHaveBeenCalled();
});
