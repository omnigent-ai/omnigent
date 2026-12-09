import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import type * as ConversationsModule from "@/hooks/useConversations";
import type * as MobileViewportModule from "@/hooks/useIsMobileViewport";
import type { Space } from "@/spaces/api/spaceApi";
import { FactoryProjectGate } from "./FactoryTicketBoard";
import { FactoryHomeSpaceDialog } from "./FactoryHomeSpaceDialog";
import { FactoryProjectHomeSpace } from "./FactoryProjectHomeSpace";
import { ProjectHomeTitle } from "./ProjectHomeHeader";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const PROJECT = `/v1/projects/${PROJECT_ID}`;

const ownership = vi.hoisted(() => ({ owned: true }));
const actions = vi.hoisted(() => ({
  openRename: () => undefined,
  openSettings: () => undefined,
  openDelete: () => undefined,
  onMenuOpen: () => undefined,
  onMenuClose: () => undefined,
  onCloseAutoFocus: () => undefined,
}));

vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => ({
  ...(await importOriginal<typeof MobileViewportModule>()),
  useIsMobileViewport: () => false,
}));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "owner@example.com" }));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useProjects: () => ({
    data: ownership.owned ? [{ id: PROJECT_ID, name: "Payments" }] : [],
    isPending: false,
    isSuccess: true,
  }),
  useProjectConfig: () => ({ data: {} }),
}));
vi.mock("@/components/ProjectIconPicker", () => ({ ProjectLandingIcon: () => null }));
vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: () => ({ actions, dialogs: null }) }));
vi.mock("@/spaces/ui/SpaceView", () => ({
  SpaceView: ({
    space,
    renderToolbar,
  }: {
    space: Space;
    renderToolbar: (commentsButton: React.ReactNode) => React.ReactNode;
  }) => (
    <div data-testid="mock-space-view" data-space-id={space.id}>
      <div role="toolbar">{renderToolbar(<button type="button">Comments</button>)}</div>
      <div>Space content for {space.name}</div>
    </div>
  ),
}));

function makeSpace(id: string, name: string, overrides: Partial<Space> = {}): Space {
  return {
    id,
    name,
    owner_id: "owner@example.com",
    viewer_id: "owner@example.com",
    published_revision: "rev1",
    version: "1",
    permissions: { read: true, write_data: true, publish: true, manage: true },
    share_mode: "space",
    ...overrides,
  };
}

function serverInfo({ spaces = true }: { spaces?: boolean } = {}) {
  return {
    ...FALLBACK_SERVER_INFO,
    factory_available: true,
    features: {
      ...FALLBACK_SERVER_INFO.features,
      factory: true,
      spaces,
    },
  };
}

function stubServer({
  homeSpaceId,
  spaces = [
    makeSpace("overview_1", "Project Overview"),
    makeSpace("tpl_1", "Template Blueprint", { share_mode: "template" }),
    makeSpace("ops_2", "Ops Board"),
  ],
  missingSpaceIds = new Set<string>(),
}: {
  homeSpaceId: string | null;
  spaces?: Space[];
  missingSpaceIds?: Set<string>;
}) {
  const state = {
    homeSpaceId,
    requests: [] as { method: string; path: string; body: unknown }[],
  };
  const settings = () => ({
    project_id: PROJECT_ID,
    enabled: true,
    beta_available: true,
    mandate: "",
    stages: { stages: [{ id: "open", name: "Open" }] },
    permission_level: LEVEL_MANAGE,
    ...(ownership.owned ? { board_readers: [], home_space_id: state.homeSpaceId } : {}),
  });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      state.requests.push({ method, path: url.pathname, body });

      if (url.pathname === "/v1/factory/shared-projects" && method === "GET") {
        return Response.json({
          data: ownership.owned ? [] : [{ id: PROJECT_ID, name: "Payments" }],
          next_cursor: null,
        });
      }
      if (url.pathname === `${PROJECT}/factory` && method === "GET") {
        return Response.json(settings());
      }
      if (url.pathname === `${PROJECT}/factory/settings` && method === "PATCH") {
        const patch = body as { home_space_id?: string | null };
        if ("home_space_id" in patch) state.homeSpaceId = patch.home_space_id ?? null;
        return Response.json(settings());
      }
      if (url.pathname === `${PROJECT}/tickets/summary` && method === "GET") {
        return Response.json({ stages: [{ id: "open", count: 0, exact: true }] });
      }
      if (url.pathname === `${PROJECT}/tickets` && method === "GET") {
        return Response.json({ items: [], next_cursor: null });
      }
      if (url.pathname === `${PROJECT}/factory/identities` && method === "GET") {
        return Response.json({ identities: [] });
      }
      if (url.pathname === `${PROJECT}/tickets/card-status` && method === "POST") {
        return Response.json({ statuses: {} });
      }
      if (url.pathname === "/v1/spaces" && method === "GET") {
        return Response.json({ items: spaces, next_cursor: null });
      }
      const spaceMatch = /^\/v1\/spaces\/([^/]+)$/.exec(url.pathname);
      if (spaceMatch && method === "GET") {
        const id = spaceMatch[1];
        if (missingSpaceIds.has(id)) {
          return Response.json(
            { error: { code: "NOT_FOUND", message: "Not found" } },
            { status: 404 },
          );
        }
        const found = spaces.find((s) => s.id === id);
        if (!found) {
          return Response.json(
            { error: { code: "NOT_FOUND", message: "Not found" } },
            { status: 404 },
          );
        }
        return Response.json(found);
      }
      return Response.json({});
    }),
  );
  return state;
}

function renderWithProviders(
  ui: React.ReactNode,
  {
    initialEntry = "/projects/Payments",
    spaces = true,
  }: { initialEntry?: string; spaces?: boolean } = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={serverInfo({ spaces })}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[initialEntry]}>
            <Routes>
              <Route path="/projects/:projectName" element={ui} />
              <Route path="/space/:spaceId" element={<div data-testid="standalone-space" />} />
              <Route path="/space" element={<div data-testid="space-list" />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  ownership.owned = true;
  vi.unstubAllGlobals();
});

describe("Factory Home Space", () => {
  it("hides the Home tab when no space is linked, and shows Home first once linked while keeping Board default", async () => {
    const unlinked = stubServer({ homeSpaceId: null });
    const { unmount } = renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
    );

    const navUnlinked = await screen.findByRole("navigation", { name: "Project views" });
    expect(
      within(navUnlinked)
        .getAllByRole("link")
        .map((el) => el.textContent),
    ).toEqual(["Board", "Summary", "Rules"]);
    expect(unlinked.requests.some((r) => r.path.startsWith("/v1/spaces"))).toBe(false);
    unmount();

    const linked = stubServer({ homeSpaceId: "overview_1" });
    renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
    );

    const navLinked = await screen.findByRole("navigation", { name: "Project views" });
    const tabs = within(navLinked).getAllByRole("link");
    expect(tabs.map((el) => el.textContent)).toEqual(["Home", "Board", "Summary", "Rules"]);
    expect(tabs[1]).toHaveAttribute("aria-current", "page");
    // Board load does not fetch the linked space until the owner opens Home.
    expect(linked.requests.some((r) => r.path === "/v1/spaces/overview_1")).toBe(false);

    fireEvent.click(tabs[0]);
    const view = await screen.findByTestId("mock-space-view");
    expect(view).toHaveAttribute("data-space-id", "overview_1");
    expect(within(view).getByText("Space content for Project Overview")).toBeInTheDocument();
  });

  it("hides the Home tab when spaces is disabled or the viewer is not the owner", async () => {
    stubServer({ homeSpaceId: "overview_1" });
    const { unmount } = renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
      { spaces: false },
    );
    const navDisabled = await screen.findByRole("navigation", { name: "Project views" });
    expect(
      within(navDisabled)
        .getAllByRole("link")
        .map((el) => el.textContent),
    ).toEqual(["Board", "Summary", "Rules"]);
    unmount();

    ownership.owned = false;
    stubServer({ homeSpaceId: "overview_1" });
    renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
    );
    const navMember = await screen.findByRole("navigation", { name: "Project views" });
    expect(
      within(navMember)
        .getAllByRole("link")
        .map((el) => el.textContent),
    ).toEqual(["Board", "Summary", "Rules"]);
  });

  it("shows a recovery state when the linked Home space is gone", async () => {
    stubServer({ homeSpaceId: "deleted_1", missingSpaceIds: new Set(["deleted_1"]) });
    const onChangeSpace = vi.fn();
    const onUnlink = vi.fn();
    renderWithProviders(
      <FactoryProjectHomeSpace
        spaceId="deleted_1"
        active
        onChangeSpace={onChangeSpace}
        onUnlink={onUnlink}
      />,
    );

    expect(await screen.findByText(/This Home space is no longer available/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Choose another space" }));
    expect(onChangeSpace).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Remove Home space" }));
    expect(onUnlink).toHaveBeenCalledTimes(1);
  });

  it("lets the owner pick a non-template space or remove the Home space in the dialog", async () => {
    const server = stubServer({ homeSpaceId: "overview_1" });
    const onClose = vi.fn();
    const onSaved = vi.fn();
    renderWithProviders(
      <FactoryHomeSpaceDialog
        projectId={PROJECT_ID}
        projectName="Payments"
        onClose={onClose}
        onSaved={onSaved}
      />,
    );

    const radios = await screen.findAllByRole("radio");
    expect(radios.map((r) => r.textContent)).toEqual(["Ops Board", "Project Overview"]);
    expect(radios[1]).toHaveAttribute("aria-checked", "true");

    fireEvent.click(radios[0]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith("ops_2");
    });
    expect(server.requests).toContainEqual({
      method: "PATCH",
      path: `${PROJECT}/factory/settings`,
      body: { home_space_id: "ops_2" },
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("exposes Home space in the owner project menu only when spaces is enabled", async () => {
    stubServer({ homeSpaceId: null });
    renderWithProviders(<ProjectHomeTitle projectName="Payments" />);

    const trigger = await screen.findByRole("button", { name: "Project actions for Payments" });
    fireEvent.pointerDown(trigger, { button: 0 });

    expect(await screen.findByTestId("project-home-space")).toBeInTheDocument();
  });
});
