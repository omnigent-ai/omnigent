import "fake-indexeddb/auto";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RunnerOfflineError } from "@/hooks/useWorkspaceChangedFiles";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ExtensionCatalogItem } from "../types";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { isExtensionPayloadWithinBudget } from "../rpc/validation";
import { HOST_METHOD_PERMISSIONS } from "./registry";
import { resetExtensionStorageForTests } from "./storage";

const { navigate, identityRef, serverRef, authenticatedFetchMock } = vi.hoisted(() => ({
  navigate: vi.fn(),
  authenticatedFetchMock: vi.fn(),
  identityRef: { current: "user@example.com" as string | null },
  serverRef: { current: "server-a" as string | null },
}));
vi.mock("@/lib/routing", () => ({ useNavigate: () => navigate }));
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: authenticatedFetchMock,
  resolveIdentity: async () => identityRef.current,
}));
vi.mock("@/lib/host", () => ({ getOmnigentServerIdentity: () => serverRef.current }));
vi.mock("next-themes", () => ({ useTheme: () => ({ resolvedTheme: "dark" }) }));

import { useExtensionHostServices } from "./useExtensionHostServices";

// The sidebar's Mine list, as New Chat discovers session agents from it.
const mine = { current: { data: undefined as object | undefined, isError: false } };
const sidebarData = {
  get mine() {
    return mine.current;
  },
} as unknown as Parameters<typeof SidebarDataContext.Provider>[0]["value"];

const extension: ExtensionCatalogItem = {
  object: "extension",
  id: "acme.review",
  display_name: "Review",
  distribution: "acme-review",
  version: "1.0.0",
  extension_api: 1,
  status: "enabled",
  permissions: [
    "agents.read",
    "navigation",
    "projects.read",
    "projects.write",
    "sandboxes.read",
    "sessions.read",
    "storage.user",
  ],
  pages: [
    {
      id: "acme.review.dashboard",
      title: "Dashboard",
      route: "dashboard",
      view: "dashboard",
    },
  ],
  primary_navigation: [],
  browser: {
    declared: true,
    has_styles: false,
    digest: "digest",
    script_url: "/script",
    style_url: null,
  },
};
const signal = () => new AbortController().signal;
const queryClient = new QueryClient();
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

beforeEach(async () => {
  navigate.mockReset();
  authenticatedFetchMock.mockReset();
  queryClient.clear();
  identityRef.current = "user@example.com";
  serverRef.current = "server-a";
  await resetExtensionStorageForTests();
});

describe("useExtensionHostServices", () => {
  it("declares a permission rule for every exposed host method", () => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });
    expect(Object.keys(result.current.methods).sort()).toEqual(
      Object.keys(HOST_METHOD_PERMISSIONS).sort(),
    );
  });

  it("routes only to pages owned by the extension and preserves params", () => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });
    act(() => {
      result.current.methods["navigation.openPage"]?.(
        { pageId: "acme.review.dashboard", params: { tab: "files" } },
        signal(),
      );
    });
    expect(navigate).toHaveBeenCalledWith({
      pathname: "/extensions/acme.review/dashboard",
      search: "?tab=files",
    });

    expect(() =>
      result.current.methods["navigation.openPage"]?.({ pageId: "other.page" }, signal()),
    ).toThrow("Page is not owned by extension");
  });

  it("opens sessions and the new-session page through parent routing", () => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });
    act(() => {
      result.current.methods["navigation.openSession"]?.({ sessionId: "conv_123" }, signal());
      result.current.methods["navigation.openNewSession"]?.({}, signal());
    });

    expect(navigate).toHaveBeenNthCalledWith(1, "/c/conv_123");
    expect(navigate).toHaveBeenNthCalledWith(2, "/");
  });

  it("returns theme snapshots and emits theme state", () => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    expect(result.current.methods["theme.getCurrent"]?.({}, signal())).toEqual({ theme: "dark" });
    expect(result.current.events).toEqual({ "theme.changed": { theme: "dark" } });
  });

  it("lists only the projected session summary through the host method", async () => {
    authenticatedFetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({
          data: [
            {
              id: "conv_1",
              title: "One",
              status: "idle",
              workspace: "/workspace",
              created_at: 1,
              updated_at: 2,
              owner: "hidden",
            },
          ],
          has_more: false,
          last_id: "conv_1",
        }),
        { status: 200 },
      ),
    );
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    await expect(result.current.methods["sessions.listPage"]?.({}, signal())).resolves.toEqual({
      sessions: [
        {
          id: "conv_1",
          title: "One",
          status: "idle",
          titleProvisional: false,
          unread: false,
          workspace: "/workspace",
          gitBranch: null,
          projectId: null,
          createdAt: 1,
          updatedAt: 2,
        },
      ],
      nextCursor: null,
      hasMore: false,
    });
  });

  it("exposes a cached preview separately from canonical session pages", async () => {
    queryClient.setQueryData(["conversations", "", true], {
      pages: [
        {
          data: [
            {
              id: "conv_cached",
              title: "Cached",
              status: "idle",
              workspace: "/workspace",
              created_at: 1,
              updated_at: 2,
              archived: false,
            },
          ],
          has_more: true,
          last_id: "conv_cached",
        },
      ],
      pageParams: [undefined],
    });
    queryClient.setQueryData(
      ["projects"],
      [
        { id: "proj_1", name: "Alpha", icon: "🅰️" },
        { id: null, name: "Legacy", icon: null },
      ],
    );
    authenticatedFetchMock.mockResolvedValue(
      new Response(JSON.stringify({ data: [], has_more: false, last_id: null }), {
        status: 200,
      }),
    );
    const { result } = renderHook(() => useExtensionHostServices(extension), {
      wrapper,
    });

    expect(result.current.methods["sessions.getCached"]?.({}, signal())).toMatchObject([
      { id: "conv_cached", title: "Cached" },
    ]);
    expect(result.current.methods["projects.list"]?.({}, signal())).toEqual([
      { id: "proj_1", name: "Alpha", icon: "🅰️" },
    ]);
    expect(authenticatedFetchMock).not.toHaveBeenCalled();

    await result.current.methods["sessions.listPage"]?.({}, signal());
    expect(authenticatedFetchMock).toHaveBeenCalledOnce();
  });

  it.each([true, false])(
    "paginates from the server when a cache with has_more=%s has gaps",
    async (hasMore) => {
      const rows = ["a", "b", "c", "d"].map((id, index) => ({
        id,
        title: id,
        status: "idle",
        created_at: 1,
        updated_at: 4 - index,
      }));
      queryClient.setQueryData(["conversations", "", true], {
        pages: [{ data: [rows[0], rows[3]], has_more: hasMore, last_id: "d" }],
        pageParams: [undefined],
      });
      authenticatedFetchMock.mockImplementation(async (url: string) => {
        const after = new URL(url, "http://localhost").searchParams.get("after");
        const start = after ? rows.findIndex((row) => row.id === after) + 1 : 0;
        const data = rows.slice(start, start + 2);
        return new Response(
          JSON.stringify({
            data,
            has_more: start + data.length < rows.length,
            last_id: data.at(-1)?.id ?? null,
          }),
        );
      });
      const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

      expect(
        await result.current.methods["sessions.listPage"]?.({ limit: 2 }, signal()),
      ).toMatchObject({
        sessions: [{ id: "a" }, { id: "b" }],
        nextCursor: "b",
        hasMore: true,
      });
      expect(
        await result.current.methods["sessions.listPage"]?.({ after: "b", limit: 2 }, signal()),
      ).toMatchObject({
        sessions: [{ id: "c" }, { id: "d" }],
        nextCursor: null,
        hasMore: false,
      });
      expect(authenticatedFetchMock).toHaveBeenCalledTimes(2);
    },
  );

  it("does not read the cache after cancellation", () => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });
    const controller = new AbortController();
    controller.abort();
    expect(() => result.current.methods["sessions.getCached"]?.({}, controller.signal)).toThrow(
      "Host operation cancelled",
    );
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  it("opens a prefilled new session, resolving the project name", async () => {
    const projects = new Response(
      JSON.stringify({ object: "list", data: [{ id: "p1", name: "Alpha & co" }] }),
      { status: 200 },
    );
    authenticatedFetchMock.mockResolvedValueOnce(projects).mockResolvedValueOnce(projects.clone());
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    await result.current.methods["navigation.openNewSession"]?.(
      {
        projectId: "p1",
        prompt: "Triage\nbug 7",
        agent: "triager",
        harness: "claude-sdk",
        sandboxProvider: "modal",
      },
      signal(),
    );
    expect(navigate).toHaveBeenCalledWith(expect.objectContaining({ pathname: "/" }));
    const search = new URLSearchParams(navigate.mock.calls[0][0].search);
    expect(Object.fromEntries(search)).toEqual({
      project: "Alpha & co",
      prompt: "Triage\nbug 7",
      agent: "triager",
      harness: "claude-sdk",
      sandbox_provider: "modal",
    });
    await expect(
      result.current.methods["navigation.openNewSession"]?.({ projectId: "missing" }, signal()),
    ).rejects.toMatchObject({ code: "InvalidParams", message: "Project not found" });
  });

  it.each([
    [{ prompt: "   " }, "prompt is invalid"],
    [{ prompt: "x".repeat(16_001) }, "prompt is invalid"],
    [{ projectId: null }, "projectId is invalid"],
    [{ agent: 7 }, "agent is invalid"],
    [{ sandboxProvider: "x".repeat(257) }, "sandboxProvider is invalid"],
  ])("rejects invalid new-session params %j", async (params, message) => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    await expect(
      result.current.methods["navigation.openNewSession"]?.(params, signal()),
    ).rejects.toMatchObject({ code: "InvalidParams", message });
    expect(navigate).not.toHaveBeenCalled();
  });

  describe("new-session discovery", () => {
    const agentsPage = {
      data: [
        { id: "ag_claude", name: "claude-native-ui", harness: "claude-native", builtin: true },
        { id: "ag_polly", name: "polly", harness: "claude-sdk", builtin: true },
        { id: "ag_triager", name: "triager", harness: "pi", builtin: false, created_at: 100 },
        { id: "ag_nessie", name: "nessie", harness: "claude-sdk", builtin: true },
      ],
    };
    const harnessCatalog = {
      data: [
        { id: "claude-sdk", label: "Claude Agent SDK" },
        { id: "pi", label: "Pi" },
        { id: "openai-agents", label: "OpenAI Agents" },
      ],
    };
    const respond = (url: string, agents = agentsPage) =>
      new Response(JSON.stringify(url.startsWith("/v1/harnesses") ? harnessCatalog : agents), {
        status: 200,
      });
    const renderDiscovery = (
      info: ServerInfo | "loading" = FALLBACK_SERVER_INFO,
      rows?: object[],
    ) => {
      mine.current = { data: rows && { pages: [{ data: rows }] }, isError: false };
      return renderHook(() => useExtensionHostServices(extension), {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={queryClient}>
            <CapabilitiesProvider info={info}>
              <SidebarDataContext.Provider value={sidebarData}>
                {children}
              </SidebarDataContext.Provider>
            </CapabilitiesProvider>
          </QueryClientProvider>
        ),
      });
    };

    it("lists agents with a shared harness catalog that stays within the RPC budget for large catalogs", async () => {
      authenticatedFetchMock.mockImplementation(async (url: string) => respond(url));
      const { result } = renderDiscovery(FALLBACK_SERVER_INFO, []);

      const payload = (await result.current.methods["agents.list"]?.({}, signal())) as {
        agents: { name: string; kind: string; supportsHarnessChoice: boolean }[];
        harnesses: { id: string; label: string }[];
      };

      expect(payload.agents).toEqual([
        {
          name: "claude-native-ui",
          label: "Claude Code",
          kind: "harness",
          harness: "claude-native",
          supportsHarnessChoice: false,
        },
        {
          name: "polly",
          label: "Polly",
          kind: "agent",
          harness: "claude-sdk",
          supportsHarnessChoice: true,
        },
        {
          name: "triager",
          label: "Triager",
          kind: "agent",
          harness: "pi",
          supportsHarnessChoice: true,
        },
      ]);
      expect(payload.harnesses).toEqual(
        expect.arrayContaining([
          { id: "claude-sdk", label: "Claude Agent SDK" },
          { id: "openai-agents", label: "OpenAI Agents" },
        ]),
      );

      queryClient.clear();
      const largeCatalog = {
        data: Array.from({ length: 120 }, (_, index) => ({
          id: `ag_${index}`,
          name: `agent-${index}`,
          harness: "claude-sdk",
          builtin: false,
        })),
      };
      authenticatedFetchMock.mockImplementation(async (url: string) => respond(url, largeCatalog));
      const largePayload = await result.current.methods["agents.list"]?.({}, signal());
      expect(isExtensionPayloadWithinBudget(largePayload)).toBe(true);
    });

    it("waits for recent sessions and merges custom agents without leaking session ids", async () => {
      authenticatedFetchMock.mockImplementation(async (url: string) => respond(url));
      const { result, rerender } = renderDiscovery(FALLBACK_SERVER_INFO);
      let settled = false;
      const promise = result.current.methods["agents.list"]?.({}, signal()).then((payload) => {
        settled = true;
        return payload;
      });
      await Promise.resolve();
      expect(settled).toBe(false);

      mine.current = {
        data: {
          pages: [
            {
              data: [
                { id: "conv_1", agent_id: "ag_reviewer", agent_name: "reviewer", created_at: 50 },
                { id: "conv_2", agent_id: "ag_triager_2", agent_name: "triager", created_at: 200 },
              ],
            },
          ],
        },
        isError: false,
      };
      rerender();

      const payload = (await promise) as { agents: unknown[] };
      expect(payload.agents).toEqual(
        expect.arrayContaining([
          {
            name: "reviewer",
            label: "Reviewer",
            kind: "agent",
            harness: null,
            supportsHarnessChoice: false,
          },
          {
            name: "triager",
            label: "Triager",
            kind: "agent",
            harness: null,
            supportsHarnessChoice: false,
          },
        ]),
      );
      expect(payload.agents).toHaveLength(4);
      expect(JSON.stringify(payload)).not.toContain("conv_");
    });

    it("lists only the agents a curated deployment offers", async () => {
      authenticatedFetchMock.mockImplementation(async (url: string) => respond(url));
      const { result } = renderDiscovery(
        {
          ...FALLBACK_SERVER_INFO,
          picker: { restrictToAgentNames: new Set(["triager"]), defaultAgentName: null },
        },
        [],
      );

      const payload = (await result.current.methods["agents.list"]?.({}, signal())) as {
        agents: unknown[];
      };

      expect(payload.agents).toMatchObject([{ name: "triager" }]);
    });

    it.each([
      [
        true,
        [
          { id: "modal", label: "Modal Sandbox" },
          { id: "daytona", label: "Daytona Sandbox" },
        ],
      ],
      [false, []],
    ])("lists sandbox providers when managed_sandboxes_enabled=%s", (enabled, expected) => {
      const { result } = renderDiscovery(
        {
          ...FALLBACK_SERVER_INFO,
          managed_sandboxes_enabled: enabled,
          sandbox_provider: "modal",
          sandbox_providers: ["modal", "daytona"],
        },
        [],
      );

      expect(result.current.methods["sandboxes.listProviders"]?.({}, signal())).toEqual(expected);
    });
  });

  it("returns a session's pull request and only opens URLs it handed out", async () => {
    authenticatedFetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          object: "session.github.info",
          available: true,
          pr: {
            number: 42,
            title: "Add canvas",
            state: "OPEN",
            url: "https://github.com/acme/repo/pull/42",
            is_draft: false,
            author: "me",
            base_ref: "main",
            head_ref: "feat",
            checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
          },
        }),
        { status: 200 },
      ),
    );
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    await expect(
      result.current.methods["navigation.openExternal"]?.(
        { url: "https://github.com/acme/repo/pull/42" },
        signal(),
      ),
    ).rejects.toMatchObject({ code: "PermissionDenied" });

    await expect(
      result.current.methods["sessions.pullRequest"]?.({ sessionId: "conv_1" }, signal()),
    ).resolves.toEqual({
      number: 42,
      title: "Add canvas",
      state: "OPEN",
      url: "https://github.com/acme/repo/pull/42",
    });
    expect(authenticatedFetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv_1/resources/github");

    await result.current.methods["navigation.openExternal"]?.(
      { url: "https://github.com/acme/repo/pull/42" },
      signal(),
    );
    expect(open).toHaveBeenCalledWith(
      "https://github.com/acme/repo/pull/42",
      "_blank",
      "noopener,noreferrer",
    );
    open.mockRestore();
  });

  it.each([
    { server: "current", stored: true },
    { server: "older", stored: false },
  ])("answers offline from the $server server's stored pull request", async ({ stored }) => {
    authenticatedFetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        url.includes("/resources/github")
          ? new Response(
              JSON.stringify({ error: { code: "runner_unavailable", message: "offline" } }),
              { status: 503 },
            )
          : new Response(
              JSON.stringify({
                object: "list",
                data: [
                  {
                    url: "https://github.com/acme/repo/pull/42",
                    host: "github.com",
                    repository: "acme/repo",
                    number: 42,
                    title: "Add canvas",
                    relationship: "created",
                    state: "MERGED",
                  },
                ],
                // A linked PR with a fetched state answers even before the server imports
                // the session; only an empty list then can't mean "no PR".
                synced: false,
              }),
              { status: 200 },
            ),
      ),
    );
    const { result } = renderHook(() => useExtensionHostServices(extension), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, session_pull_requests: stored }}>
          {wrapper({ children })}
        </CapabilitiesProvider>
      ),
    });

    const answer = result.current.methods["sessions.pullRequest"]?.(
      { sessionId: "conv_1" },
      signal(),
    );
    if (stored) {
      await expect(answer).resolves.toEqual({
        number: 42,
        title: "Add canvas",
        state: "MERGED",
        url: "https://github.com/acme/repo/pull/42",
      });
    } else {
      // Servers without stored PRs surface the runner's offline error.
      await expect(answer).rejects.toBeInstanceOf(RunnerOfflineError);
    }
    expect(authenticatedFetchMock.mock.calls.map(([url]) => url)).toEqual(
      stored
        ? ["/v1/sessions/conv_1/resources/github", "/v1/sessions/conv_1/pull-requests?limit=100"]
        : ["/v1/sessions/conv_1/resources/github"],
    );
  });

  it.each([
    {
      case: "a stored PR the host never fetched",
      status: 200,
      data: [{ state: null }],
      synced: true,
    },
    { case: "a session the server hasn't imported", status: 200, data: [], synced: false },
    { case: "a failed stored read", status: 500, data: [], synced: true },
  ])("keeps the offline error for $case", async ({ status, data, synced }) => {
    authenticatedFetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        url.includes("/resources/github")
          ? new Response(
              JSON.stringify({ error: { code: "runner_unavailable", message: "offline" } }),
              { status: 503 },
            )
          : new Response(
              JSON.stringify({
                object: "list",
                data: data.map((pr) => ({
                  url: "https://github.com/acme/repo/pull/42",
                  host: "github.com",
                  repository: "acme/repo",
                  number: 42,
                  relationship: "created",
                  ...pr,
                })),
                synced,
              }),
              { status },
            ),
      ),
    );
    const { result } = renderHook(() => useExtensionHostServices(extension), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, session_pull_requests: true }}>
          {wrapper({ children })}
        </CapabilitiesProvider>
      ),
    });

    const error = await result.current.methods["sessions.pullRequest"]?.(
      { sessionId: "conv_1" },
      signal(),
    ).catch((thrown: unknown) => thrown);
    expect(error).toBeInstanceOf(RunnerOfflineError);
    expect((error as Error).cause !== undefined).toBe(status !== 200);
  });

  it("does not hand out a pull request's URL once the call is cancelled", async () => {
    let resolvePullRequest!: (response: Response) => void;
    authenticatedFetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePullRequest = resolve;
      }),
    );
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });
    const controller = new AbortController();

    const pullRequest = result.current.methods["sessions.pullRequest"]?.(
      { sessionId: "conv_cancelled" },
      controller.signal,
    );
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledOnce());
    controller.abort();
    resolvePullRequest(
      new Response(
        JSON.stringify({
          object: "session.github.info",
          available: true,
          pr: {
            number: 7,
            title: "Late answer",
            state: "OPEN",
            url: "https://github.com/acme/repo/pull/7",
            is_draft: false,
            author: "me",
            base_ref: "main",
            head_ref: "feat",
            checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
          },
        }),
        { status: 200 },
      ),
    );

    await expect(pullRequest).rejects.toMatchObject({ name: "AbortError" });
    await expect(
      result.current.methods["navigation.openExternal"]?.(
        { url: "https://github.com/acme/repo/pull/7" },
        signal(),
      ),
    ).rejects.toMatchObject({ code: "PermissionDenied" });
    expect(open).not.toHaveBeenCalled();
    open.mockRestore();
  });

  it("does not make session pages wait behind pull-request enrichment", async () => {
    let resolvePullRequest!: (response: Response) => void;
    const pullRequestResponse = new Promise<Response>((resolve) => {
      resolvePullRequest = resolve;
    });
    authenticatedFetchMock.mockImplementation((url: string) => {
      if (url.includes("/resources/github")) return pullRequestResponse;
      return Promise.resolve(
        new Response(JSON.stringify({ data: [], has_more: false, last_id: null }), { status: 200 }),
      );
    });
    const { result } = renderHook(() => useExtensionHostServices(extension), {
      wrapper,
    });

    const pullRequest = result.current.methods["sessions.pullRequest"]?.(
      { sessionId: "conv_slow" },
      signal(),
    );
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledOnce());
    const page = result.current.methods["sessions.listPage"]?.({}, signal());
    await waitFor(() =>
      expect(authenticatedFetchMock).toHaveBeenCalledWith(
        expect.stringMatching(/^\/v1\/sessions\?/),
        expect.anything(),
      ),
    );

    resolvePullRequest(
      new Response(
        JSON.stringify({
          object: "session.github.info",
          available: false,
          pr: null,
        }),
        { status: 200 },
      ),
    );
    await expect(page).resolves.toMatchObject({ sessions: [] });
    await expect(pullRequest).resolves.toBeNull();
  });

  it("lists projects and creates one while refreshing the sidebar's project list", async () => {
    authenticatedFetchMock
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            object: "list",
            data: [{ id: "p1", name: "Alpha", config: { icon: "🅰️" } }],
          }),
          { status: 200 },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "p2", name: "Beta", config: {} }), { status: 200 }),
      );
    const invalidate = vi.spyOn(queryClient, "invalidateQueries").mockResolvedValue(undefined);
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    await expect(result.current.methods["projects.list"]?.({}, signal())).resolves.toEqual([
      { id: "p1", name: "Alpha", icon: "🅰️" },
    ]);
    await expect(
      result.current.methods["projects.create"]?.({ name: "  Beta " }, signal()),
    ).resolves.toEqual({ id: "p2", name: "Beta", icon: null });
    const [, init] = authenticatedFetchMock.mock.calls[1] as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({ name: "Beta" });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["projects"] });
    invalidate.mockRestore();
  });

  it("keeps sessions methods absent for existing extension permissions", () => {
    const existing = { ...extension, permissions: ["navigation", "storage.user"] };
    const { result } = renderHook(() => useExtensionHostServices(existing), { wrapper });

    expect(result.current.methods["sessions.getCached"]).toBeUndefined();
    expect(result.current.methods["sessions.listPage"]).toBeUndefined();
    expect(result.current.methods["projects.list"]).toBeUndefined();
    expect(result.current.methods["projects.create"]).toBeUndefined();
    expect(result.current.methods["agents.list"]).toBeUndefined();
    expect(result.current.methods["sandboxes.listProviders"]).toBeUndefined();
    expect(result.current.methods["navigation.openSession"]).toBeDefined();
    expect(result.current.methods["storage.user.get"]).toBeDefined();
  });

  it("omits methods whose permissions were not granted", () => {
    const denied = { ...extension, permissions: [] };
    const { result } = renderHook(() => useExtensionHostServices(denied), { wrapper });

    expect(Object.keys(result.current.methods).sort()).toEqual([
      "theme.getCurrent",
      "theme.subscribe",
    ]);
  });

  it("refuses storage until both user and server identities resolve", async () => {
    identityRef.current = null;
    serverRef.current = null;
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });

    await expect(
      result.current.methods["storage.user.get"]?.({ key: "layout" }, signal()),
    ).rejects.toMatchObject({ code: "Unavailable" });
  });

  it("persists extension-scoped values through the storage service", async () => {
    const { result } = renderHook(() => useExtensionHostServices(extension), { wrapper });
    await act(() =>
      result.current.methods["storage.user.set"]?.({ key: "layout", value: { x: 1 } }, signal()),
    );

    await expect(
      result.current.methods["storage.user.get"]?.({ key: "layout" }, signal()),
    ).resolves.toEqual({ x: 1 });
  });
});
