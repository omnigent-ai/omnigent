// Guards Factory roster sharing, role visibility and session-state reconciliation.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type Conversation, useMoveToProject } from "@/hooks/useConversations";
import { useSession } from "@/hooks/useSession";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys, type ProjectIdentity } from "@/lib/factoryApi";
import { projectByIdKey } from "@/lib/projectsApi";
import {
  useFactoryRoleTabTitle,
  useFactorySessionTeam,
  useFactorySessionProjectSharePath,
  useSidebarSharedTeamSessions,
  useSidebarTeamSessions,
} from "./useFactorySessionRole";
import { useFactoryLead } from "./useFactoryLead";
import { useFactoryRolePins } from "@/lib/factoryRolePinPreferences";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  localStorage.clear();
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
  const { result, rerender, unmount } = renderHook(
    ({ loaded }: { loaded: Conversation[] }) => ({
      reader: useSidebarSharedTeamSessions(projectId, true, "owner@example.com", loaded),
      board: useFactoryLead(projectId),
    }),
    { wrapper, initialProps: { loaded: [] as Conversation[] } },
  );
  await waitFor(() => expect(result.current.reader.sessions[0]?.id).toBe("lead"));
  expect(result.current.reader.sessions[0].labels).toEqual({
    "omnigent.project_identity_id": "orchestrator",
  });
  rerender({
    loaded: [
      {
        id: "lead",
        object: "conversation",
        title: "Loaded lead",
        created_at: 1,
        updated_at: 1,
        permission_level: 1,
        project_id: projectId,
        owner: "owner@example.com",
        labels: { custom: "kept" },
      },
    ],
  });
  expect(result.current.reader.sessions[0].labels).toEqual({
    custom: "kept",
    "omnigent.project_identity_id": "orchestrator",
  });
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

it.each([true, false])(
  "keeps a worker heading its role's family out of the sidebar only with Factory on: %s",
  async (factoryOn) => {
    const projectId = "example-project";
    const session = (id: string, extra: Partial<Conversation> = {}): Conversation => ({
      id,
      object: "conversation",
      title: id,
      created_at: 0,
      updated_at: 0,
      permission_level: null,
      project_id: projectId,
      status: "idle",
      labels: {},
      ...extra,
    });
    const roleFamily = { id: "old-role", representative_id: "worker", pinned: false };
    // No role row is loaded, so only the role-created family asks for the project's settings.
    const rows = [
      session("worker", { family: { ...roleFamily, role_created: true } }),
      session("nested", { family: { ...roleFamily, role_created: true } }),
      session("person-family", {
        family: { id: "person", representative_id: "person-family", pinned: false },
      }),
      session("elsewhere", {
        project_id: "other-project",
        family: { id: "other", representative_id: "elsewhere", pinned: false, role_created: true },
      }),
    ];
    vi.stubGlobal("fetch", (input: RequestInfo | URL) => {
      const url = new URL(input instanceof Request ? input.url : String(input), location.origin);
      if (url.pathname.endsWith("/identities"))
        return Promise.resolve(Response.json({ data: [], next_cursor: null }));
      // The other project has Factory off, so its role-created family stays listed.
      if (url.pathname.endsWith("/factory"))
        return Promise.resolve(
          Response.json({ enabled: factoryOn && url.pathname.includes(projectId) }),
        );
      throw new Error(`Unexpected request: ${url.pathname}`);
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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
    const { result, unmount } = renderHook(() => useSidebarTeamSessions(rows, "viewer"), {
      wrapper,
    });
    const ids = () => result.current.map((row) => row.id);
    const listed = ["worker", "nested", "person-family", "elsewhere"];
    // Until the project's settings say Factory is on, every row stays listed.
    expect(ids()).toEqual(listed);
    await waitFor(() =>
      expect(client.getQueryData(factoryKeys.settings(projectId))).toEqual({
        enabled: factoryOn,
      }),
    );
    await waitFor(() => expect(ids()).toEqual(factoryOn ? ["person-family", "elsewhere"] : listed));
    unmount();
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

it("follows a file and then an unfile in the same view back to the session's own Share", async () => {
  const project = { id: "project", name: "Work", sessions_follow_project_acl: true };
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input), location.origin);
    if (url.pathname === "/v1/projects")
      return Promise.resolve(Response.json({ object: "list", data: [project] }));
    const { project_id: projectId } = JSON.parse(String(init?.body)) as { project_id: string };
    return Promise.resolve(
      Response.json({
        id: "session",
        object: "conversation",
        title: "Session",
        created_at: 0,
        updated_at: 1,
        project_id: projectId || null,
      }),
    );
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["projects"], [project]);
  client.setQueryData(["session", "session"], {
    id: "session",
    projectId: null,
    parentSessionId: null,
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  // The modal decides from the session's snapshot, as here.
  const { result } = renderHook(
    () => {
      const { session } = useSession("session");
      return {
        move: useMoveToProject(),
        sharePath: useFactorySessionProjectSharePath(
          session && {
            id: session.id,
            project_id: session.projectId,
            parent_session_id: session.parentSessionId,
          },
        ),
      };
    },
    { wrapper },
  );
  expect(result.current.sharePath).toBeNull();

  await act(() => result.current.move.mutateAsync({ id: "session", project: "Work" }));
  await waitFor(() =>
    expect(result.current.sharePath).toBe("/projects/Work?projectId=project&share=open"),
  );
  await act(() => result.current.move.mutateAsync({ id: "session", project: "" }));
  await waitFor(() => expect(result.current.sharePath).toBeNull());
});

it.each([true, false])(
  "uses a cached governing parent for project sharing (loaded=%s)",
  (loaded) => {
    const client = new QueryClient();
    client.setQueryData(
      ["projects"],
      [{ id: "project", name: "Work", factory_enabled: true, sessions_follow_project_acl: true }],
    );
    if (loaded)
      client.setQueryData(["conversation-backfill", "parent"], {
        id: "parent",
        project_id: "project",
      });
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () =>
        useFactorySessionProjectSharePath({
          id: "child",
          parent_session_id: "parent",
          project_id: null,
        }),
      { wrapper },
    );
    expect(result.current).toBe(loaded ? "/projects/Work?projectId=project&share=open" : null);
    expect(fetchMock).not.toHaveBeenCalled();
  },
);
