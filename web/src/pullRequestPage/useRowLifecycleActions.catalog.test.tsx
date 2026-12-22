// A Pull Requests list row's draft changes where the session's host serves the pull request
// metadata catalog: marked for a stamped answer, and recorded into the catalog as the login
// that made them, with when the call was sent, so a session that moved hosts orders them right.

import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const host = vi.hoisted(() => ({
  served: new Set<string>(),
  write: vi.fn(),
  catalog: null as unknown,
}));
vi.mock("sonner", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), dismiss: vi.fn() }),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => ({ features: {} }) }));
vi.mock("@/lib/workspaceApi", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  enabledWorkspaceRoutes: () => ["server"],
  servingRoutes: async () => ({
    serving: [{ route: "server", key: "server:session-1", served: host.served }],
    failures: [],
  }),
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  writePullRequestRpc: host.write,
  readPullRequestRpc: vi.fn(),
}));
vi.mock("@/lib/pullRequestMetadata/lifecycle", () => {
  const catalog = () => host.catalog as { client: unknown; scheduler: unknown } | null;
  return {
    pullRequestMetadataEnabled: () => catalog() !== null,
    pullRequestMetadataScheduler: () => catalog()?.scheduler ?? null,
    pullRequestMetadataClient: () => catalog()?.client ?? null,
  };
});

import { PullRequestMetadataClient } from "@/lib/pullRequestMetadata/client";
import type { PullRequestMetadataScheduler } from "@/lib/pullRequestMetadata/scheduler";
import type { Namespace } from "@/lib/pullRequestMetadata/store";
import type { WorkspaceClient } from "@/lib/workspaceApi";

import { resetLifecycleActionsForTests } from "./pullRequestLifecycleActions";
import {
  resetPullRequestPageRoutesForTests,
  usePullRequestPageRoute,
} from "./pullRequestPageRoute";
import { resetStateChainsForTests } from "./pullRequestStateChain";
import { type LifecycleRow, useRowLifecycleActions } from "./useRowLifecycleActions";

const PR = "https://github.com/acme/app/pull/42";
const SESSION = "session-1";
const SERVED = [
  // The page's route needs its reads served.
  "GetPullRequest",
  "ListPullRequestFiles",
  "GetPullRequestDiff",
  "ListPullRequestCommits",
  "ListReviewThreads",
  "ListReviewThreadComments",
  "SetPullRequestDraft",
  "pull_request_metadata.v1",
  "pull_request_metadata.revalidate.v1",
];
const SCOPE = JSON.stringify(["https://omnigent.example.com", "/api"]);
const NAMESPACE: Namespace = {
  id: JSON.stringify(["v1", SCOPE, "user-1"]),
  scope: SCOPE,
  userId: "user-1",
};
const HOST_ONE = { sessionId: SESSION, hostId: "host-1", githubHost: "github.com", login: "dev" };
const HOST_TWO = { ...HOST_ONE, hostId: "host-2" };

const listed = new Map<string, LifecycleRow>([
  [
    PR,
    {
      url: PR,
      number: 42,
      paletteName: "#42 Fix the build",
      pr: { state: "OPEN", is_draft: false, head_sha: "a".repeat(40) },
    },
  ],
]);

let client: PullRequestMetadataClient;
const rolledBack: string[] = [];

/** A draft change's answer, stamped by `hostId` as `login` at `readAt`. */
function stamped(hostId: string, readAt: number, login: string | null = "dev") {
  return {
    object: "session.github.pr_draft",
    pr_url: PR,
    is_draft: true,
    pull_request_metadata: {
      read_at: readAt,
      host_id: hostId,
      boot_id: "boot-1",
      ...(login ? { login, account: "active" } : { login_unresolved: "login_unknown" }),
    },
  };
}

async function convertToDraft(): Promise<[string, unknown][]> {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const view = renderHook(
    () => ({
      route: usePullRequestPageRoute(SESSION),
      rows: useRowLifecycleActions(SESSION, true, listed),
    }),
    { wrapper },
  );
  await waitFor(() => expect(view.result.current.route).not.toBe("loading"));
  view.rerender();
  const convert = view.result.current.rows
    .actionsFor(listed.get(PR)!)
    .find((action) => action.id === "lifecycle:convert_to_draft");
  act(() => convert!.run());
  await waitFor(() => expect(host.write).toHaveBeenCalledTimes(1));
  // The change has been answered once its write's promise settles.
  await act(async () => {
    await host.write.mock.results[0].value;
  });
  const requests: [string, unknown][] = [];
  const workspace = new Proxy(
    {},
    {
      get: (_target, method: string) => async (request: unknown) => {
        requests.push([method, request]);
        return { payload: {} };
      },
    },
  ) as unknown as WorkspaceClient;
  await host.write.mock.calls[0][1].call(workspace);
  return requests;
}

beforeEach(async () => {
  globalThis.indexedDB = new IDBFactory();
  host.served = new Set(SERVED);
  host.write.mockReset();
  rolledBack.length = 0;
  client = new PullRequestMetadataClient({
    namespace: NAMESPACE,
    enabled: () => true,
    flushDelayMs: 0,
  });
  await client.ready;
  const scheduler = {
    hostDisabled: () => false,
    subscribeHosts: () => () => {},
    hostRolledBack: (sessionId: string) => rolledBack.push(sessionId),
  } as unknown as PullRequestMetadataScheduler;
  host.catalog = { client, scheduler };
});
afterEach(() => {
  cleanup();
  client.close();
  host.catalog = null;
  resetPullRequestPageRoutesForTests();
  resetLifecycleActionsForTests();
  resetStateChainsForTests();
});

describe("a row's draft change on the catalog", () => {
  it("marks its call and records the answer as the login that made it", async () => {
    host.write.mockResolvedValue(stamped("host-1", 50));

    const requests = await convertToDraft();

    expect(requests).toEqual([
      ["setPullRequestDraft", { prUrl: PR, draft: true, pullRequestMetadataSdk: true }],
    ]);
    expect(client.get({ pr: PR, reader: HOST_ONE })?.data.isDraft).toBe(true);
  });

  it("moves the session back to the host that answered, with the call's send time", async () => {
    // The session moved from host one to host two before the row's change was sent.
    client.recordRead(HOST_ONE, PR, {
      sentAt: Date.now() - 2000,
      readAt: 10,
      data: { title: "Host one" },
      fields: ["title"],
    });
    client.recordRead(HOST_TWO, PR, {
      sentAt: Date.now() - 1000,
      readAt: 10,
      data: { title: "Host two" },
      fields: ["title"],
    });
    host.write.mockResolvedValue(stamped("host-1", 5));

    await convertToDraft();

    expect(client.get({ pr: PR, reader: HOST_ONE })?.data.isDraft).toBe(true);
    expect(client.get({ pr: PR, reader: HOST_TWO })).toBeUndefined();
  });

  it("records nothing for an answer naming no login", async () => {
    host.write.mockResolvedValue(stamped("host-1", 50, null));

    await convertToDraft();

    // Under no reader at all.
    expect(client.lookup(SESSION, "github.com", PR)).toBeUndefined();
    expect(rolledBack).toEqual([]);
  });

  it("turns the catalog off for the session where its host answers unstamped", async () => {
    host.write.mockResolvedValue({ object: "session.github.pr_draft", pr_url: PR, is_draft: true });

    await convertToDraft();

    expect(rolledBack).toEqual([SESSION]);
    expect(client.get({ pr: PR, reader: HOST_ONE })).toBeUndefined();
  });

  it("sends the change unmarked where the catalog is off", async () => {
    host.catalog = null;
    host.write.mockResolvedValue({ object: "session.github.pr_draft", pr_url: PR, is_draft: true });

    const requests = await convertToDraft();

    expect(requests).toEqual([["setPullRequestDraft", { prUrl: PR, draft: true }]]);
    expect(client.get({ pr: PR, reader: HOST_ONE })).toBeUndefined();
  });
});
