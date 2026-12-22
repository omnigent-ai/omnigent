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
    </>
  );
}

it("notes the chat a push moved from on the new entry, without the host's navigation", () => {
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
  expect(hostNavigate).not.toHaveBeenCalled();
});
