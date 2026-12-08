// @vitest-environment-options {"url":"http://app.example.test/"}
// Guards shared-project discovery, owner filtering and revocation across real sidebar hooks.
import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { useFactoryProject } from "@/projectHome/useFactoryProject";
import { Sidebar } from "./Sidebar";

function OpenProject() {
  const location = useLocation();
  const project = useFactoryProject("Shared launch plan");
  return (
    <>
      <output data-testid="opened-location">{location.pathname + location.search}</output>
      <output data-testid="opened-project">
        {location.pathname.startsWith("/projects/")
          ? `${project.projectId}:${project.owner}:${project.canCreateSession}`
          : ""}
      </output>
    </>
  );
}

let client: QueryClient;
afterEach(() => {
  cleanup();
  client?.clear();
  localStorage.clear();
  vi.unstubAllGlobals();
});

it("lists the server's shared projects only in the selected owner scope and removes revoked access", async () => {
  localStorage.clear();
  let shared = true;
  const own = { id: "b".repeat(32), name: "Personal roadmap" };
  const other = {
    id: "a".repeat(32),
    name: "Shared launch plan",
    object: "project",
    config: {},
    shared: true,
    permission_level: 1,
  };
  const mine = {
    id: "conv_mine",
    title: "My release notes",
    owner: "member@example.test",
    permission_level: 4,
    created_at: 1,
    updated_at: 1,
    labels: {},
  };
  const theirs = {
    ...mine,
    id: "conv_shared",
    title: "Shared review notes",
    owner: "owner@example.test",
    permission_level: 1,
  };
  const namesake = { id: "d".repeat(32), name: other.name };
  const page = (data: unknown[]) => ({ object: "list", data, has_more: false, last_id: null });
  // Shapes from the real-store route journey: owned folders and the separately authorized shared page.
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(
        input instanceof Request ? input.url : String(input),
        window.location.origin,
      );
      let body: unknown = page([]);
      let status = 200;
      if (url.pathname === "/v1/me") body = { user_id: "member@example.test" };
      else if (url.pathname === "/v1/sessions") {
        const visibility = url.searchParams.get("visibility");
        if (url.searchParams.has("project"))
          return new Response(JSON.stringify(page([])), { status: 200 });
        body = page(
          visibility === "archived"
            ? []
            : visibility === "mine"
              ? [mine]
              : visibility === "shared"
                ? shared
                  ? [theirs]
                  : []
                : shared
                  ? [mine, theirs]
                  : [mine],
        );
      } else if (url.pathname === "/v1/sessions/projects") body = [own, namesake];
      else if (url.pathname === `/v1/projects/${namesake.id}` && init?.method === "PATCH") {
        namesake.name = JSON.parse(String(init.body)).name;
        body = namesake;
      } else if (url.pathname === "/v1/projects/order")
        body = { sort_mode: "name", ordered_project_ids: [] };
      else if (url.pathname === "/v1/factory/shared-projects")
        body = { object: "list", data: shared ? [other] : [], next_cursor: null };
      else if (url.pathname === `/v1/projects/${other.id}/factory`) {
        status = shared ? 200 : 404;
        body = shared
          ? { enabled: true, permission_level: 1 }
          : { error: { message: "Project not found" } };
      } else if (url.pathname === "/v1/user/settings") body = {};
      else if (url.pathname === "/v1/hosts") body = { hosts: [] };
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          factory_available: true,
          features: { sidebar_grouping_ui: true },
        }}
      >
        <SidebarDataProvider config={{ ...sidebarConfig, sharedAvailable: true }}>
          <TooltipProvider>
            <MemoryRouter>
              <Sidebar open onClose={() => {}} />
              <OpenProject />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  await screen.findByRole("button", { name: own.name });
  await screen.findByText(mine.title);
  expect(screen.queryByText(theirs.title)).toBeNull();
  const openOwners = () => {
    fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
    expect(screen.getByRole("menuitemcheckbox", { name: "Archived" })).toBeInTheDocument();
    expect(screen.getByTestId("session-property-visibility-menu")).toHaveTextContent(
      "Property visibility",
    );
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
  };
  openOwners();
  fireEvent.click(screen.getByTestId("session-filter-shared"));
  await waitFor(() =>
    expect(screen.getByTitle(`Shared project: ${other.name}`)).toBeInTheDocument(),
  );
  expect(screen.queryByRole("button", { name: own.name })).toBeNull();
  await screen.findByText(theirs.title);
  expect(screen.queryByText(mine.title)).toBeNull();
  openOwners();
  fireEvent.click(screen.getByTestId("session-owner-mine"));
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  await screen.findByRole("button", { name: own.name });
  await screen.findByText(mine.title);
  expect(screen.getByTitle(`Shared project: ${other.name}`)).toBeInTheDocument();
  expect(screen.getByText(theirs.title)).toBeInTheDocument();
  openOwners();
  fireEvent.click(screen.getByTestId("session-filter-mine"));
  expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull();
  expect(screen.queryByText(theirs.title)).toBeNull();
  openOwners();
  fireEvent.click(screen.getByTestId("session-filter-shared"));
  const sharedLink = await screen.findByTitle(`Shared project: ${other.name}`);
  expect(sharedLink).toHaveAttribute(
    "href",
    `/projects/Shared%20launch%20plan?projectId=${other.id}`,
  );
  fireEvent.click(sharedLink);
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`),
  );
  expect(sharedLink).toHaveAttribute("aria-current", "page");
  openOwners();
  fireEvent.click(screen.getByTestId("session-owner-mine"));
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  const ownedNamesake = await screen.findByRole("button", { name: namesake.name });
  expect(ownedNamesake).not.toHaveAttribute("aria-current", "page");
  expect(sharedLink).toHaveAttribute("aria-current", "page");
  fireEvent.doubleClick(ownedNamesake);
  const rename = screen.getByTestId("rename-project-inline-input");
  fireEvent.change(rename, { target: { value: "My renamed plan" } });
  fireEvent.keyDown(rename, { key: "Enter" });
  await screen.findByRole("button", { name: "My renamed plan" });
  expect(screen.getByTestId("opened-location")).toHaveTextContent(
    `/projects/Shared%20launch%20plan?projectId=${other.id}`,
  );
  expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`);
  shared = false;
  await act(async () => {
    await client.invalidateQueries();
  });
  await waitFor(() => expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull());
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent("null:false:false"),
  );
});
