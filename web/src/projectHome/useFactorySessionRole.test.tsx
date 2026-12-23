// Guards Factory roster sharing, role visibility and session-state reconciliation.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { WatchedSessionIdsContext } from "@/hooks/SessionUpdatesProvider";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys, type ProjectIdentity } from "@/lib/factoryApi";
import { projectByIdKey } from "@/lib/projectsApi";
import {
  useFactoryRoleTabTitle,
  useFactorySessionTeam,
  useSidebarSharedTeamSessions,
  useSidebarTeamSessions,
  useSidebarProjectRunning,
} from "./useFactorySessionRole";
import { useFactoryLead } from "./useFactoryLead";
import { useFactoryRolePins } from "@/lib/factoryRolePinPreferences";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  localStorage.clear();
});

it("drops unadmitted running summaries while preserving loaded role activity", () => {
  const projectId = "example-project";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(factoryKeys.settings(projectId), { enabled: true });
  const roles = [
    {
      id: "builder",
      active_session_id: "builder-session",
      active_session: {
        id: "builder-session",
        title: "Builder",
        state: "running",
        pending_elicitations_count: 0,
        blocked_on: null,
        updated_at: 1,
      },
    },
  ];
  client.setQueryData(factoryKeys.identities(projectId), { data: roles, next_cursor: null });
  const row: Conversation = {
    id: "lead",
    object: "conversation",
    title: "Lead",
    created_at: 1,
    updated_at: 1,
    permission_level: 4,
    project_id: projectId,
    status: "idle",
    labels: { "omnigent.project_identity_id": "orchestrator" },
  };
  const requests: string[] = [];
  vi.stubGlobal("fetch", (input: RequestInfo | URL) => {
    requests.push(String(input));
    return Promise.resolve(Response.json({ data: roles, next_cursor: null }));
  });
  function Activity({ rows }: { rows: Conversation[] }) {
    useSidebarTeamSessions(rows);
    const running = useSidebarProjectRunning(projectId, rows);
    return <output aria-label="Project activity">{running ? "Working" : null}</output>;
  }
  const noWatches = new Set<string>();
  const summaryWatch = new Set(["builder-session"]);
  function App({
    rows,
    watched = noWatches,
  }: {
    rows: Conversation[];
    watched?: ReadonlySet<string>;
  }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, factory_available: true, features: { factory: true } }}
        >
          <WatchedSessionIdsContext.Provider value={watched}>
            <Activity rows={rows} />
          </WatchedSessionIdsContext.Provider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const view = render(<App rows={[row]} watched={summaryWatch} />);
  expect(screen.getByLabelText("Project activity")).toHaveTextContent("Working");
  view.rerender(<App rows={[row]} />);
  expect(screen.getByLabelText("Project activity")).toBeEmptyDOMElement();
  view.rerender(<App rows={[{ ...row, status: "running" }]} />);
  expect(screen.getByLabelText("Project activity")).toHaveTextContent("Working");
  view.rerender(<App rows={[]} />);
  expect(screen.getByLabelText("Project activity")).toBeEmptyDOMElement();
  expect(
    client.getQueryData<{ data: typeof roles }>(factoryKeys.identities(projectId))?.data,
  ).toEqual(roles);
  expect(requests).toEqual([]);
  view.unmount();
  client.clear();
});

it("shares one summary-enabled roster request between the reader and board", async () => {
  const projectId = "shared-project";
  const requests: string[] = [];
  vi.stubGlobal("fetch", (input: RequestInfo | URL) => {
    const url = new URL(input instanceof Request ? input.url : String(input), location.origin);
    requests.push(url.pathname + url.search);
    return Promise.resolve(
      Response.json({
        data: [
          {
            id: "orchestrator",
            is_lead: true,
            active_session_id: "lead",
            active_session: {
              id: "lead",
              title: "Lead",
              state: "idle",
              pending_elicitations_count: 0,
              blocked_on: null,
              updated_at: 1,
            },
          },
        ],
        next_cursor: null,
      }),
    );
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
        {children}
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const { result, unmount } = renderHook(
    () => ({
      reader: useSidebarSharedTeamSessions(projectId, true, "owner@example.com"),
      board: useFactoryLead(projectId),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.reader.sessions[0]?.id).toBe("lead"));
  expect(result.current.board.lead?.active_session_id).toBe("lead");
  const request = `/v1/projects/${projectId}/identities?limit=100&include_sessions=true`;
  expect(requests).toEqual([request]);
  await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(projectId) }));
  expect(requests).toEqual([request, request]);
  expect(result.current.reader.sessions[0]?.id).toBe("lead");
  unmount();
  client.clear();
});

it.each([true, false])(
  "keeps roles flat and deduplicates pinned attention roles, with session summaries %s",
  async (includeSessions) => {
    const projectId = "example-project";
    const role = (id: string, extra: Partial<Conversation> = {}): Conversation => ({
      id,
      object: "conversation",
      title: id,
      created_at: 0,
      updated_at: 0,
      permission_level: null,
      project_id: projectId,
      status: "idle",
      labels: { "omnigent.project_identity_id": id },
      family: { id: "team", representative_id: "lead", pinned: false },
      ...extra,
    });
    const rows = [
      role("lead"),
      role("question", { pending_elicitations_count: 1, parent_session_id: "lead" }),
      role("approval", { status: "running", blocked_on: "permission", parent_session_id: "lead" }),
      role("idle"),
      role("stale-block", { blocked_on: "permission" }),
      role("retired", { pending_elicitations_count: 1 }),
      role("child", { labels: {}, parent_session_id: "question" }),
      role("family-peer", { labels: {} }),
      role("ordinary", { labels: {}, family: undefined }),
    ];
    let roster = rows.slice(0, 6).map((row): ProjectIdentity => ({
      id: row.id === "lead" ? "orchestrator" : row.id,
      name: row.id,
      is_lead: row.id === "lead",
      instructions: "",
      session_overrides: {},
      active_session_id: row.id,
      ...(includeSessions
        ? {
            active_session: {
              id: row.id,
              title: row.title,
              state:
                (row.pending_elicitations_count ?? 0) > 0 ||
                (row.status === "running" && row.blocked_on)
                  ? "waiting for approval"
                  : row.status!,
              pending_elicitations_count: row.pending_elicitations_count ?? 0,
              blocked_on: row.blocked_on ?? null,
              updated_at: row.updated_at,
            },
          }
        : {}),
      created_by_session_id: null,
      router: false,
      retired: row.id === "retired" ? { retired_at: 1, reason: "Retired" } : null,
    }));
    const requests: string[] = [];
    vi.stubGlobal("fetch", (input: RequestInfo | URL) => {
      const url = new URL(input instanceof Request ? input.url : String(input), location.origin);
      requests.push(url.pathname + url.search);
      if (url.pathname === `/v1/projects/${projectId}/identities`)
        return Promise.resolve(Response.json({ data: roster, next_cursor: null }));
      if (url.pathname === `/v1/projects/${projectId}/factory`)
        return Promise.resolve(Response.json({ enabled: true }));
      throw new Error(`Unexpected request: ${url.pathname}`);
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(factoryKeys.settings(projectId), { enabled: true });
    // An existing roster observer triggers the same bounded read used by the sidebar.
    client.setQueryData(factoryKeys.identities(projectId), { data: [] });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{
            ...FALLBACK_SERVER_INFO,
            factory_available: true,
            features: { ...FALLBACK_SERVER_INFO.features, factory: true },
          }}
        >
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
    const pinControls = renderHook(() => useFactoryRolePins([projectId], "viewer", true), {
      wrapper,
    });
    const { result, rerender, unmount } = renderHook(
      ({ sessions }) => useSidebarTeamSessions(sessions, "viewer"),
      { initialProps: { sessions: rows }, wrapper },
    );
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(projectId) }));
    const ids = () => result.current.map((row) => row.id);
    await waitFor(() => expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]));
    const awaitingRole = roster.find((identity) => identity.id === "question")!;
    act(() => pinControls.result.current.togglePin(projectId, awaitingRole));
    expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]);
    act(() => pinControls.result.current.togglePin(projectId, awaitingRole));
    expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]);
    const idleRole = roster.find((identity) => identity.id === "idle")!;
    act(() => pinControls.result.current.togglePin(projectId, idleRole));
    expect(ids()).toEqual(["lead", "question", "approval", "idle", "ordinary"]);
    act(() => pinControls.result.current.togglePin(projectId, idleRole));
    expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]);
    const leadRole = roster.find((identity) => identity.is_lead)!;
    act(() => pinControls.result.current.togglePin(projectId, leadRole));
    expect(ids()).toEqual(["question", "approval", "ordinary"]);
    act(() => pinControls.result.current.togglePin(projectId, leadRole));
    expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]);
    for (const row of result.current) {
      expect(row.family).toBeUndefined();
      expect(row.parent_session_id ?? null).toBeNull();
    }
    expect(requests).toEqual([
      `/v1/projects/${projectId}/identities?limit=100&include_sessions=true`,
    ]);
    rerender({
      sessions: rows.map((row) => (row.id === "idle" ? { ...row, status: "failed" } : row)),
    });
    expect(ids()).toEqual(["lead", "question", "approval", "idle", "ordinary"]);
    rerender({
      sessions: rows.map((row) =>
        row.id === "idle"
          ? { ...row, labels: { ...row.labels, "omnigent.latest_activity_error": "error" } }
          : row,
      ),
    });
    expect(ids()).toContain("idle");
    rerender({
      sessions: rows.map((row) => (row.id === "idle" ? { ...row, status: "running" } : row)),
    });
    expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]);
    if (includeSessions) {
      const setRoleState = (state: string) =>
        act(() => {
          client.setQueryData(factoryKeys.identities(projectId), {
            data: roster.map((identity) =>
              identity.id === "idle"
                ? { ...identity, active_session: { ...identity.active_session!, state } }
                : identity,
            ),
          });
        });
      setRoleState("error");
      rerender({ sessions: rows.filter((row) => row.id !== "idle") });
      await waitFor(() => expect(ids()).toContain("idle"));
      expect(result.current.find((row) => row.id === "idle")?.status).toBe("failed");
      setRoleState("running");
      await waitFor(() => expect(ids()).not.toContain("idle"));
      setRoleState("idle");
    }
    rerender({ sessions: rows });
    const mountAwaitingRow = (session: Conversation) =>
      renderHook(
        () =>
          useFactorySessionTeam({
            sessionId: session.id,
            projectId,
            labels: session.labels,
            sidebar: true,
          }),
        { wrapper },
      );
    const questionRow = mountAwaitingRow(rows[1]);
    await act(async () => {});
    expect(questionRow.result.current?.role.id).toBe("question");
    expect(requests).toHaveLength(1);
    // An awaiting row can also appear after the shared cache becomes stale.
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.now() + 31_000);
    const approvalRow = mountAwaitingRow(rows[2]);
    await act(async () => {});
    expect(approvalRow.result.current?.role.id).toBe("approval");
    expect(requests).toHaveLength(1);
    rerender({ sessions: rows.filter((row) => row.id !== "lead" && row.id !== "question") });
    expect(ids().sort()).toEqual(
      (includeSessions
        ? ["lead", "question", "approval", "ordinary"]
        : ["approval", "ordinary"]
      ).sort(),
    );
    if (includeSessions) {
      act(() => {
        client.setQueryData(factoryKeys.identities(projectId), {
          data: roster.map(({ active_session: _summary, ...identity }) => identity),
        });
      });
      await waitFor(() => expect(ids()).toEqual(["approval", "ordinary"]));
      rerender({ sessions: rows });
      expect(ids()).toEqual(["lead", "question", "approval", "ordinary"]);
      act(() => {
        client.setQueryData(factoryKeys.identities(projectId), { data: roster });
      });
    }
    rerender({
      sessions: rows
        .filter((row) => row.id !== "lead" && row.id !== "question")
        .map((row) => ({ ...row, owner: "other@example.com" })),
    });
    expect(ids()).toEqual(["approval", "ordinary"]);
    // Resolved local session state wins over an older roster snapshot.
    rerender({
      sessions: rows.map((row) => ({ ...row, pending_elicitations_count: 0, status: "idle" })),
    });
    expect(ids()).toEqual(["lead", "ordinary"]);
    roster = [];
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(projectId) }));
    await waitFor(() => expect(result.current).toHaveLength(rows.length));
    unmount();
    questionRow.unmount();
    approvalRow.unmount();
    pinControls.unmount();
    client.clear();
  },
);

describe("useFactoryRoleTabTitle", () => {
  const projectId = "payments-project";
  const roleSession = (identityId: string, parentSessionId: string | null = null) => ({
    id: `${identityId}-session`,
    parentSessionId,
    projectId,
    labels: { "omnigent.project_identity_id": identityId },
  });
  const identity = (id: string, name: string): ProjectIdentity => ({
    id,
    name,
    is_lead: id === "orchestrator",
    instructions: "",
    session_overrides: {},
    active_session_id: `${id}-session`,
    created_by_session_id: null,
    router: false,
    retired: null,
  });

  function renderTitle(
    session: ReturnType<typeof roleSession>,
    cache: { roster?: boolean; summaries?: boolean; shared?: boolean },
  ) {
    const requests: string[] = [];
    vi.stubGlobal("fetch", (input: RequestInfo | URL) => {
      requests.push(String(input instanceof Request ? input.url : input));
      return Promise.resolve(Response.json({}, { status: 500 }));
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    if (cache.roster) {
      client.setQueryData(factoryKeys.settings(projectId), { enabled: true });
      client.setQueryData(factoryKeys.identities(projectId), {
        data: [identity("orchestrator", "Lead"), identity("reviewer", "Reviewer")],
        next_cursor: null,
      });
    }
    if (cache.summaries)
      client.setQueryData(["projects"], [{ id: projectId, name: "Payments migration" }]);
    if (cache.shared)
      client.setQueryData(projectByIdKey(projectId), { id: projectId, name: "Shared payments" });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
    const { result } = renderHook(() => useFactoryRoleTabTitle(session), { wrapper });
    return { title: result.current, requests };
  }

  it.each([
    ["the Lead, by its project", roleSession("orchestrator"), "Payments migration"],
    ["another role, with its project", roleSession("reviewer"), "Reviewer · Payments migration"],
    ["no title for a role's sub-agent", roleSession("reviewer", "reviewer-session"), null],
  ])("names %s", (_case, session, expected) => {
    const { title, requests } = renderTitle(session, { roster: true, summaries: true });
    expect(title).toBe(expected);
    expect(requests).toEqual([]);
  });

  it("names a shared project the viewer's list doesn't have", () => {
    expect(renderTitle(roleSession("orchestrator"), { roster: true, shared: true }).title).toBe(
      "Shared payments",
    );
  });

  it.each([
    ["the project", { roster: true }],
    ["the role", { summaries: true }],
  ])("has no title while %s is loading, and asks for nothing", (_case, cache) => {
    const { title, requests } = renderTitle(roleSession("reviewer"), cache);
    expect(title).toBeNull();
    expect(requests).toEqual([]);
  });
});
