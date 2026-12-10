// Team journeys guard in-page Lead navigation, native modified clicks and the no-session action.
import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, createEvent, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import { FactoryTeamDialog } from "./FactoryTeamDialog";
import { FactoryTeamPanel } from "./FactoryTeamPanel";

const PROJECT_ID = "example-project";
const INITIAL_LOCATION = `/projects/Example?projectId=${PROJECT_ID}&tool=team&ticket=example-ticket&chat=other-session&tab=home`;
const lead = {
  id: "orchestrator",
  name: "Lead",
  is_lead: true,
  active_session_id: "lead-1",
  instructions: "Coordinate project work.",
  session_overrides: {},
};
const designer = { id: "designer", name: "Designer", active_session_id: "designer-1" };

function Location() {
  const location = useLocation();
  return <output aria-label="Location">{location.pathname + location.search}</output>;
}

afterEach(cleanup);

function TeamPanelJourney() {
  const [memberId, setMemberId] = useState<string | null>(null);
  return (
    <>
      <FactoryTeamPanel
        projectId={PROJECT_ID}
        reviewerSetupNeeded={false}
        focusOnOpen={false}
        onClose={() => {}}
        onEditTeam={(nextMemberId) => setMemberId(nextMemberId ?? lead.id)}
      />
      {memberId !== null && (
        <FactoryTeamDialog
          projectId={PROJECT_ID}
          projectName="Example"
          access={{ owner: true, canManage: true }}
          initialSelection={memberId}
          reviewWorkflow={false}
          onClose={() => setMemberId(null)}
        />
      )}
    </>
  );
}

function renderTeamPanel(sessionId: string | null = lead.active_session_id) {
  const client = new QueryClient();
  const key = factoryKeys.identities(PROJECT_ID);
  client.setQueryDefaults(key, { staleTime: Infinity });
  client.setQueryData(key, { data: [{ ...lead, active_session_id: sessionId }, designer] });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[INITIAL_LOCATION]}>
        <Location />
        <TeamPanelJourney />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("opens the Lead beside the board on a plain click while preserving full-session links", async () => {
  const user = userEvent.setup();
  renderTeamPanel();
  expect(screen.getByRole("link", { name: "Designer" })).toHaveAttribute("href", "/c/designer-1");
  const leadLink = screen.getByRole("link", { name: "Lead" });
  expect(leadLink).toHaveAttribute("href", "/c/lead-1");
  await user.click(leadLink);
  expect(screen.getByLabelText("Location")).toHaveTextContent(
    `/projects/Example?projectId=${PROJECT_ID}&session=lead-1`,
  );
});

it("keeps a Lead without a session in the team and opens its session controls", async () => {
  const user = userEvent.setup();
  renderTeamPanel(null);
  const leadRow = screen.getByRole("button", { name: /Lead\s*No session/ });
  expect(screen.queryByRole("link", { name: "Lead" })).toBeNull();
  await user.click(leadRow);
  const dialog = await screen.findByRole("dialog", { name: "Team" });
  expect(within(dialog).getByRole("textbox", { name: "Charter" })).toHaveValue(lead.instructions);
  expect(within(dialog).getByRole("button", { name: "Start session" })).toBeEnabled();
  expect(screen.getByLabelText("Location")).toHaveTextContent(INITIAL_LOCATION);
});

it.each([
  ["Ctrl", { ctrlKey: true }],
  ["Cmd", { metaKey: true }],
  ["Shift", { shiftKey: true }],
  ["Alt", { altKey: true }],
  ["middle button", { button: 1 }],
])("leaves a %s click on the Lead link to the browser", (_label, modifiers) => {
  renderTeamPanel();
  const leadLink = screen.getByRole("link", { name: "Lead" });
  const event = createEvent.click(leadLink, { button: 0, ...modifiers });
  fireEvent(leadLink, event);
  expect(event.defaultPrevented).toBe(false);
  expect(leadLink).toHaveAttribute("href", "/c/lead-1");
  expect(screen.getByLabelText("Location")).toHaveTextContent(INITIAL_LOCATION);
});
