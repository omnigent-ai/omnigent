// Guards sender badges across direct/project sharing, Factory config shapes and cached project reads on remount.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factorySharesKey } from "@/lib/factoryApi";
import { resolveIdentity } from "@/lib/identity";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { useSessionShared } from "@/hooks/useSessionShared";
import { FullSessionChat } from "./FullSessionChat";

const SESSION = "a".repeat(32);
const PROJECT = "b".repeat(32);
const VIEWER = "owner@example.com";
const COLLABORATOR = "collaborator@example.com";
const initialStoreState = useChatStore.getState();
const clients: QueryClient[] = [];

// The main chat page calls the hook directly, without the embedded chat's Factory gate.
function PageSharedProbe({ projectId }: { projectId: string | null }) {
  return <output data-testid="page-shared">{String(useSessionShared(SESSION, projectId))}</output>;
}

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  useChatStore.setState(initialStoreState);
  clients.splice(0).forEach((client) => client.clear());
  vi.unstubAllGlobals();
});

async function sessionView({
  owner = VIEWER,
  directlyShared = false,
  projectShared = false,
  projectSharedWithViewer = false,
  factory = true,
  project = false,
  projectFactory = false,
  projectConfig = projectFactory ? { factory: { enabled: true } } : {},
  shareStatus = 200,
  projectStatus = 200,
  cachedShares = false,
  surface = "embedded",
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
}: {
  owner?: string | null;
  directlyShared?: boolean;
  projectShared?: boolean;
  projectSharedWithViewer?: boolean;
  factory?: boolean;
  project?: boolean;
  projectFactory?: boolean;
  projectConfig?: { factory?: { enabled?: unknown } };
  shareStatus?: number;
  projectStatus?: number;
  cachedShares?: boolean;
  surface?: "embedded" | "page";
  client?: QueryClient;
} = {}) {
  const requests: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    requests.push(url.pathname);
    const json = (body: unknown, status = 200) => Response.json(body, { status });
    if (url.pathname === "/v1/me") return json({ user_id: VIEWER });
    if (url.pathname === `/v1/projects/${PROJECT}`)
      return json(
        projectSharedWithViewer
          ? { id: PROJECT, name: "Shared project", config: {}, shared: true, permission_level: 3 }
          : {
              id: PROJECT,
              name: "Own project",
              config: projectConfig,
            },
        projectStatus,
      );
    if (url.pathname === `/v1/sessions/${SESSION}/owner`) return json({ owner });
    if (url.pathname === `/v1/sessions/${SESSION}/permissions`)
      return json({
        permissions: [
          { user_id: owner, level: 4 },
          ...(directlyShared ? [{ user_id: COLLABORATOR, level: 2 }] : []),
        ],
        next_cursor: null,
      });
    if (url.pathname === `/v1/projects/${PROJECT}/factory/shares`)
      return json(
        {
          data: projectSharedWithViewer
            ? [{ user_id: VIEWER, level: "manager" }]
            : projectShared
              ? [{ user_id: COLLABORATOR, level: "editor" }]
              : [],
          next_cursor: projectShared ? "another-page" : null,
        },
        shareStatus,
      );
    return json({ error: { message: "Not found" } }, 404);
  });
  await resolveIdentity();
  clients.push(client);
  client.setQueryData(["session", SESSION], {
    id: SESSION,
    labels: {},
    permissionLevel: owner === VIEWER ? 4 : 2,
    projectId: project ? PROJECT : null,
  });
  if (cachedShares)
    client.setQueryData(factorySharesKey(PROJECT), {
      pages: [{ data: [{ user_id: COLLABORATOR, level: "editor" }], next_cursor: null }],
      pageParams: [null],
    });
  const entry = conversationRegistry.acquire(SESSION);
  entry.setState({ loadingConversation: true, sessionHarness: "claude-native" });
  const tree = (enabled: boolean) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { factory: enabled } }}>
        <MemoryRouter>
          <SidebarDataProvider identityReady={false}>
            <TooltipProvider>
              {surface === "page" ? (
                <PageSharedProbe projectId={project ? PROJECT : null} />
              ) : (
                <FullSessionChat sessionId={SESSION} />
              )}
            </TooltipProvider>
          </SidebarDataProvider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(tree(factory));
  act(() =>
    entry.setState({
      loadingConversation: false,
      sessionStatus: "idle",
      blocks: itemsToBlocks(
        [COLLABORATOR, VIEWER, undefined].map((author, index) => ({
          id: `message-${index}`,
          response_id: `turn-${index}`,
          type: "message" as const,
          role: "user" as const,
          status: "completed",
          created_by: author,
          content: [{ type: "input_text" as const, text: `Message ${index}` }],
        })),
      ),
    }),
  );
  await waitFor(() => expect(client.isFetching()).toBe(0));
  return {
    client,
    requests,
    rerender: (enabled: boolean) => view.rerender(tree(enabled)),
    unmount: view.unmount,
  };
}

it("badges a collaborator, but not the viewer or an unknown author, in a directly shared session", async () => {
  await sessionView({ directlyShared: true });
  expect(screen.getAllByTestId("message-author")).toHaveLength(1);
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  expect(screen.getByText("Message 1")).toBeInTheDocument();
  expect(screen.getByText("Message 2")).toBeInTheDocument();
});

it("badges the other author when the viewer is a collaborator", async () => {
  const { requests } = await sessionView({ owner: COLLABORATOR });
  expect(screen.getAllByTestId("message-author")).toHaveLength(1);
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  expect(requests.some((path) => path.endsWith("/permissions"))).toBe(false);
});

it("does not badge messages in a solo session", async () => {
  await sessionView();
  expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
});

it("does not badge messages when the session owner is unknown", async () => {
  await sessionView({ owner: null });
  expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
});

it.each([{}, { factory: {} }, { factory: { enabled: false } }, { factory: { enabled: "true" } }])(
  "skips share rows and reports not shared for an own project without Factory enabled (config: %j)",
  async (projectConfig) => {
    const { requests } = await sessionView({ surface: "page", project: true, projectConfig });
    expect(requests.filter((path) => path === `/v1/projects/${PROJECT}`)).toHaveLength(1);
    expect(
      requests.filter((path) => path === `/v1/projects/${PROJECT}/factory/shares`),
    ).toHaveLength(0);
    expect(screen.getByTestId("page-shared")).toHaveTextContent("false");
  },
);

it("refreshes a Factory-off project on remount so a later share shows author badges", async () => {
  const first = await sessionView({ project: true });
  expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
  first.unmount();
  const second = await sessionView({
    client: first.client,
    project: true,
    projectFactory: true,
    projectShared: true,
  });
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  const requests = [...first.requests, ...second.requests];
  expect(requests.filter((path) => path === `/v1/projects/${PROJECT}`)).toHaveLength(2);
  expect(requests.filter((path) => path === `/v1/projects/${PROJECT}/factory/shares`)).toHaveLength(
    1,
  );
});

it("keeps a Factory-enabled project read cached across chat remounts", async () => {
  const first = await sessionView({ project: true, projectFactory: true, projectShared: true });
  first.unmount();
  const second = await sessionView({
    client: first.client,
    project: true,
    projectFactory: true,
    projectShared: true,
  });
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  const requests = [...first.requests, ...second.requests];
  expect(requests.filter((path) => path === `/v1/projects/${PROJECT}`)).toHaveLength(1);
});

it("shows project-only sharing to the owner with one cached first-page query, not per message", async () => {
  const { client, requests, rerender } = await sessionView({
    project: true,
    projectFactory: true,
    projectShared: true,
  });
  expect(screen.getAllByTestId("message-author")).toHaveLength(1);
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  rerender(true);
  expect(requests.filter((path) => path.endsWith("/factory/shares"))).toHaveLength(1);
  expect(client.getQueryData(factorySharesKey(PROJECT))).toMatchObject({
    pageParams: [null],
    pages: [{ next_cursor: "another-page" }],
  });
});

// Guards implicit project-owner access, which is easy to miss because share rows omit owners.
it("badges the project owner when the viewer is the only explicit share, without reading share rows", async () => {
  const { requests, rerender } = await sessionView({
    project: true,
    projectSharedWithViewer: true,
  });
  expect(screen.getAllByTestId("message-author")).toHaveLength(1);
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  rerender(true);
  expect(requests.filter((path) => path === `/v1/projects/${PROJECT}`)).toHaveLength(1);
  expect(requests.some((path) => path.endsWith("/factory/shares"))).toBe(false);
});

// The share-row read waits for the project read, so a failed project read must not hide sharing.
it("still reads share rows when the project read fails", async () => {
  await sessionView({ project: true, projectShared: true, projectStatus: 500 });
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
});

it("badges from an already cached share list without another share request", async () => {
  const { requests } = await sessionView({
    project: true,
    projectFactory: true,
    cachedShares: true,
  });
  expect(screen.getByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  expect(requests.some((path) => path.endsWith("/factory/shares"))).toBe(false);
});

// The main chat page keeps direct-sharing attribution with Factory off, unlike the embedded chat.
it("keeps direct sharing on the main chat page with Factory off, without project lookups", async () => {
  const { requests } = await sessionView({
    surface: "page",
    directlyShared: true,
    project: true,
    factory: false,
  });
  expect(screen.getByTestId("page-shared")).toHaveTextContent("true");
  expect(requests.filter((path) => path.endsWith("/permissions"))).toHaveLength(1);
  expect(requests.some((path) => path.startsWith(`/v1/projects/${PROJECT}`))).toBe(false);
});

it.each([false, true])(
  "makes no sharing requests or badges with Factory off (project: %s)",
  async (project) => {
    const { requests } = await sessionView({
      directlyShared: true,
      projectShared: true,
      factory: false,
      project,
    });
    expect(screen.getByText("Message 0")).toBeInTheDocument();
    expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
    expect(requests.filter((path) => path.endsWith("/owner"))).toHaveLength(0);
    expect(requests.filter((path) => path.endsWith("/permissions"))).toHaveLength(0);
    expect(requests.filter((path) => path.endsWith("/factory/shares"))).toHaveLength(0);
    expect(requests.filter((path) => path === `/v1/projects/${PROJECT}`)).toHaveLength(0);
  },
);

it("starts sharing requests when Factory turns on and hides cached badges when it turns off", async () => {
  const { requests, rerender } = await sessionView({
    project: true,
    projectFactory: true,
    projectShared: true,
    factory: false,
  });
  expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
  expect(requests.filter((path) => path.endsWith("/owner"))).toHaveLength(0);
  expect(requests.filter((path) => path.endsWith("/permissions"))).toHaveLength(0);
  expect(requests.some((path) => path.endsWith("/factory/shares"))).toBe(false);
  rerender(true);
  expect(await screen.findByTestId("message-author")).toHaveAttribute("aria-label", COLLABORATOR);
  rerender(false);
  expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
  expect(requests.filter((path) => path.endsWith("/owner"))).toHaveLength(1);
  expect(requests.filter((path) => path.endsWith("/permissions"))).toHaveLength(1);
  expect(requests.filter((path) => path.endsWith("/factory/shares"))).toHaveLength(1);
});

it("refreshes badges when project sharing is revoked", async () => {
  const { client } = await sessionView({
    project: true,
    projectFactory: true,
    projectShared: true,
  });
  expect(screen.getByTestId("message-author")).toBeInTheDocument();
  act(() =>
    client.setQueryData(factorySharesKey(PROJECT), {
      pages: [{ data: [], next_cursor: null }],
      pageParams: [null],
    }),
  );
  await waitFor(() => expect(screen.queryByTestId("message-author")).not.toBeInTheDocument());
});

it("keeps solo messages unbadged when the project-share request fails", async () => {
  await sessionView({ project: true, projectFactory: true, shareStatus: 403 });
  expect(screen.queryByTestId("message-author")).not.toBeInTheDocument();
});
