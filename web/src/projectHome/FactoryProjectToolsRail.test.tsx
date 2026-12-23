// Rail journeys guard the Lead toggle, URL state, keyboard controls and attention labels.
import { useRef, type ComponentProps } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation, useSearchParams } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { useSession } from "@/hooks/useSession";
import { factoryKeys } from "@/lib/factoryApi";
import { FactoryProjectToolsRail, availableProjectTool } from "./FactoryProjectToolsRail";
import { projectToolSearch } from "./projectHomeNavigation";
import { FACTORY_SHARED_PROJECT_KEY, useFactoryProject } from "./useFactoryProject";

const PROJECT_ID = "example-project";
const SESSION_ID = "example-lead-session";

function RailJourney({
  attention,
}: Pick<ComponentProps<typeof FactoryProjectToolsRail>, "attention">) {
  const boardAndTicketRef = useRef<HTMLDivElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const tabsRef = useRef<HTMLDivElement>(null);
  const [search, setSearch] = useSearchParams();
  const location = useLocation();
  return (
    <>
      <output aria-label="Location">{location.pathname + location.search}</output>
      <FactoryProjectToolsRail
        boardAndTicketRef={boardAndTicketRef}
        innerRef={innerRef}
        tabsRef={tabsRef}
        selectedTool={availableProjectTool(search.get("tool"))}
        onSelectTool={(tool) => setSearch(projectToolSearch(search, tool!))}
        ticketPanelWidthPx={undefined}
        attention={attention}
        renderTool={(tool) => <h2>{tool}</h2>}
      >
        <p>Project board</p>
      </FactoryProjectToolsRail>
    </>
  );
}

const ROSTER = {
  object: "list",
  data: [{ id: "lead-role", name: "Lead", is_lead: true, active_session_id: SESSION_ID }],
  next_cursor: null,
};

/** Answers the roster read the Lead button makes before opening; anything else is a 404. */
function fakeServer(requests: string[] = []) {
  return async (input: RequestInfo | URL) => {
    const url = String(input);
    requests.push(url);
    return url.startsWith(`/v1/projects/${PROJECT_ID}/identities?`)
      ? Response.json(ROSTER)
      : Response.json({}, { status: 404 });
  };
}

beforeEach(() => vi.stubGlobal("fetch", fakeServer()));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("opens the existing Lead URL from the rail, shows pressed state, and toggles it closed", async () => {
  const user = userEvent.setup();
  const client = new QueryClient();
  client.setQueryData(["projects"], [{ id: PROJECT_ID, name: "Example" }]);
  const identitiesKey = factoryKeys.identities(PROJECT_ID);
  client.setQueryData(identitiesKey, {
    data: [{ is_lead: true, active_session_id: SESSION_ID }],
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={["/projects/Example?tool=team&folder=notes"]}>
          <Routes>
            <Route path="/projects/:projectName" element={<RailJourney />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  const lead = screen.getByRole("button", { name: "Lead chat" });
  const files = screen.getByRole("tab", { name: "Files" });
  expect(lead.compareDocumentPosition(files) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(lead).toHaveAttribute("aria-pressed", "false");
  await user.hover(lead);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Lead chat");
  await user.click(lead);
  await waitFor(() => expect(lead).toHaveAttribute("aria-pressed", "true"));
  expect(lead).toHaveAttribute("aria-controls", "project-session-panel");
  expect(screen.getByLabelText("Location")).toHaveTextContent(
    `/projects/Example?folder=notes&session=${SESSION_ID}`,
  );
  expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull();
  expect(screen.getByText("Project board")).toBeVisible();
  await user.click(files);
  expect(lead).toHaveAttribute("aria-pressed", "false");
  expect(screen.getByLabelText("Location")).not.toHaveTextContent("session=");
  expect(screen.getByRole("tabpanel", { name: "Files" })).toBeVisible();
  await user.click(lead);
  await waitFor(() => expect(lead).toHaveAttribute("aria-pressed", "true"));
  await user.keyboard("{Enter}");
  expect(lead).toHaveAttribute("aria-pressed", "false");
  expect(screen.getByLabelText("Location")).toHaveTextContent("/projects/Example?folder=notes");
  expect(
    within(screen.getByRole("tablist", { name: "Project tools" })).getAllByRole("tab"),
  ).toHaveLength(4);
  act(() => client.setQueryData(identitiesKey, { data: [] }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Lead chat" })).toBeNull());
});

it("preserves attention dots and reason labels for every tool, including Lead chat", async () => {
  const user = userEvent.setup();
  const client = new QueryClient();
  client.setQueryData(["projects"], [{ id: PROJECT_ID, name: "Example" }]);
  client.setQueryData(factoryKeys.identities(PROJECT_ID), {
    data: [{ is_lead: true, active_session_id: SESSION_ID }],
  });
  const attention = {
    lead: "Needs response",
    files: "New files",
    team: "No reviewer set",
    automations: "Needs repair",
  };
  function journey(marked: boolean) {
    return (
      <QueryClientProvider client={client}>
        <TooltipProvider delayDuration={0}>
          <MemoryRouter initialEntries={["/projects/Example"]}>
            <Routes>
              <Route
                path="/projects/:projectName"
                element={<RailJourney attention={marked ? attention : undefined} />}
              />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>
    );
  }
  const view = render(journey(true));
  async function checkAttention(role: string, label: string, reason: string) {
    const control = screen.getByRole(role, { name: `${label}: ${reason}` });
    expect(within(control).getByTestId("attention-dot")).toBeInTheDocument();
    act(() => control.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(`${label}: ${reason}`);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  }
  await checkAttention("button", "Lead chat", attention.lead);
  await checkAttention("tab", "Files", attention.files);
  await checkAttention("tab", "Team", attention.team);
  await checkAttention("tab", "Automations", attention.automations);
  view.rerender(journey(false));
  expect(screen.queryAllByTestId("attention-dot")).toHaveLength(0);
  expect(screen.getByRole("button", { name: "Lead chat" })).toBeInTheDocument();
  expect(screen.getByRole("tab", { name: "Team" })).toBeInTheDocument();
});

// Guards the Lead button's avatar: icon until the Lead is known, then the Lead's initials with no requests of its own.
it("shows the Lead's avatar, falling back to the chat icon, without requests of its own", async () => {
  const user = userEvent.setup();
  const requests: string[] = [];
  vi.stubGlobal("fetch", fakeServer(requests));
  // A fresh roster isn't re-read, so any request here would come from the avatar.
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(["projects"], [{ id: PROJECT_ID, name: "Example" }]);
  const identitiesKey = factoryKeys.identities(PROJECT_ID);
  client.setQueryData(identitiesKey, {
    data: [{ is_lead: true, active_session_id: SESSION_ID }],
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={["/projects/Example"]}>
          <Routes>
            <Route
              path="/projects/:projectName"
              element={<RailJourney attention={{ lead: "Needs response" }} />}
            />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  const lead = screen.getByRole("button", { name: "Lead chat: Needs response" });
  expect(within(lead).queryByTestId("rail-lead-avatar")).toBeNull();
  act(() => {
    client.setQueryData(identitiesKey, {
      data: [{ id: "lead-role", name: "Lead", is_lead: true, active_session_id: SESSION_ID }],
    });
    client.setQueryData(["session", SESSION_ID], {
      id: SESSION_ID,
      harness: "claude-native",
      agentName: "claude-native-ui",
    });
  });
  const avatar = await within(lead).findByTestId("rail-lead-avatar");
  expect(avatar).toHaveTextContent("L");
  expect(within(lead).getByTestId("attention-dot")).toBeInTheDocument();
  expect(lead).toHaveAccessibleName("Lead chat: Needs response");
  await user.click(lead);
  await waitFor(() => expect(lead).toHaveAttribute("aria-pressed", "true"));
  expect(within(lead).getByTestId("rail-lead-avatar")).toBeInTheDocument();
  // Only the open's own roster read; the avatar and its badge add none.
  expect(requests).toEqual([
    `/v1/projects/${PROJECT_ID}/identities?limit=100&include_sessions=true`,
  ]);
});

function LeadChatProbe() {
  const { session } = useSession(SESSION_ID);
  return <output aria-label="Lead chat title">{session?.title ?? ""}</output>;
}

// Guards the Lead badge's cache reader: rendered after the Lead chat, it must not break the chat's refetch.
it("refetches the Lead chat's session once when the rail's badge renders last", async () => {
  let title = "First title";
  const sessionReads: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith(`/v1/sessions/${SESSION_ID}?`)) {
        sessionReads.push(url);
        return Response.json({
          id: SESSION_ID,
          object: "session",
          title,
          harness: "claude-native",
        });
      }
      if (url.startsWith(`/v1/projects/${PROJECT_ID}/identities?`)) return Response.json(ROSTER);
      return Response.json({}, { status: 404 });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(["projects"], [{ id: PROJECT_ID, name: "Example" }]);
  client.setQueryData(factoryKeys.identities(PROJECT_ID), ROSTER);
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={["/projects/Example"]}>
          <Routes>
            <Route
              path="/projects/:projectName"
              element={
                <>
                  <LeadChatProbe />
                  <RailJourney />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  await waitFor(() =>
    expect(screen.getByLabelText("Lead chat title")).toHaveTextContent("First title"),
  );
  expect(sessionReads).toHaveLength(1);
  // The rail rendered last, so its options are the query's; the refetch must still reach the server.
  title = "Second title";
  await act(() => client.invalidateQueries({ queryKey: ["session", SESSION_ID] }));
  await waitFor(() =>
    expect(screen.getByLabelText("Lead chat title")).toHaveTextContent("Second title"),
  );
  expect(sessionReads).toHaveLength(2);
  expect(client.getQueryState(["session", SESSION_ID])?.status).toBe("success");
});

function BoardLookup() {
  const project = useFactoryProject("Shared plan");
  return <output aria-label="Board project">{String(project.projectId)}</output>;
}

it("drives the board's lookup with its own options when the rail renders last", async () => {
  let failing = false;
  let twin = false;
  let lookups = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://app.example.test");
      if (url.pathname === "/v1/factory/shared-projects") {
        lookups += 1;
        return failing
          ? Response.json({}, { status: 500 })
          : Response.json({
              object: "list",
              data: [
                { id: PROJECT_ID, name: "Shared plan", shared: true, permission_level: 1 },
                ...(twin ? [{ id: "other-project", name: "Shared plan", shared: true }] : []),
              ],
              next_cursor: null,
            });
      }
      if (url.pathname === "/v1/sessions/projects") return Response.json([]);
      if (url.pathname === `/v1/projects/${PROJECT_ID}/factory`)
        return Response.json({ enabled: true, permission_level: 1, stages: { stages: [] } });
      if (url.pathname === `/v1/projects/${PROJECT_ID}/identities`) return Response.json(ROSTER);
      return Response.json({}, { status: 404 });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // Stand in for the app's default of three retries, which only the shared options turn off.
  client.setQueryDefaults(FACTORY_SHARED_PROJECT_KEY, { retry: 3, retryDelay: 0 });
  const lookupKey = [...FACTORY_SHARED_PROJECT_KEY, "Shared plan"];
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
        <TooltipProvider delayDuration={0}>
          <MemoryRouter initialEntries={["/projects/Shared%20plan"]}>
            <Routes>
              <Route
                path="/projects/:projectName"
                element={
                  <>
                    <BoardLookup />
                    <RailJourney />
                  </>
                }
              />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(screen.getByLabelText("Board project")).toHaveTextContent(PROJECT_ID));
  expect(await screen.findByRole("button", { name: "Lead chat" })).toBeInTheDocument();
  expect(lookups).toBe(1);
  // The rail's observer set the query's options last, so this refetch runs with them: one
  // real request, no retries.
  failing = true;
  await act(async () => {
    await client.invalidateQueries({ queryKey: FACTORY_SHARED_PROJECT_KEY });
  });
  expect(lookups).toBe(2);
  expect(client.getQueryState(lookupKey)?.status).toBe("error");
  expect(screen.getByLabelText("Board project")).toHaveTextContent(PROJECT_ID);
  expect(screen.getByRole("button", { name: "Lead chat" })).toBeInTheDocument();
  failing = false;
  await act(async () => {
    await client.invalidateQueries({ queryKey: FACTORY_SHARED_PROJECT_KEY });
  });
  expect(lookups).toBe(3);
  expect(client.getQueryState(lookupKey)?.status).toBe("success");
  // An ambiguous name drops the rail's Lead with the board's project, not just the board's.
  twin = true;
  await act(async () => {
    await client.invalidateQueries({ queryKey: FACTORY_SHARED_PROJECT_KEY });
  });
  await waitFor(() => expect(screen.getByLabelText("Board project")).toHaveTextContent("null"));
  expect(screen.queryByRole("button", { name: "Lead chat" })).toBeNull();
});
