// The composer's status reads, with the real classic and Pull Requests v2 hooks: each design's
// hooks mount only while it's on, so the classic composer starts nothing of the new page's.
import { type Query, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as DesktopFeatureFlagsModule from "@/lib/desktopFeatureFlags";
import { PULL_REQUEST_CHECKS_PACING_FLAG } from "@/lib/pullRequestChecksPacing";
import type * as WorkspaceApiModule from "@/lib/workspaceApi";
import {
  PULL_REQUEST_PAGE_METHODS,
  resetPullRequestPageRoutesForTests,
} from "@/pullRequestPage/pullRequestPageRoute";

const state = vi.hoisted(() => ({
  pullRequestsV2: false,
  listeners: new Set<() => void>(),
  /** The desktop flags subscribed now, by name, with how many readers each has. */
  liveFlags: new Map<string, number>(),
  /**
   * The methods the session's host lists, by name: every one the PR page reads by default; null
   * for a route that doesn't answer.
   */
  served: null as Set<string> | null,
  /** Holds the host's answer until a test lets it through; none holds it by default. */
  answerGate: null as Promise<void> | null,
  /** How many times the session's routes were asked what they serve. */
  routeChecks: 0,
}));

// The server route is on, and its host answers what it serves; the page's real decision reads it.
vi.mock("@/lib/workspaceApi", async (importOriginal) => {
  const original = await importOriginal<typeof WorkspaceApiModule>();
  return {
    ...original,
    enabledWorkspaceRoutes: () => ["server"],
    servingRoutes: async (sessionId: string) => {
      state.routeChecks += 1;
      await state.answerGate;
      return {
        serving: state.served
          ? [{ route: "server", key: `server:${sessionId}`, served: state.served }]
          : [],
        failures: [],
      };
    },
  };
});

vi.mock("@/lib/workspaceSurfaces", async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    usePullRequestsV2: () =>
      useSyncExternalStore(
        (listener) => {
          state.listeners.add(listener);
          return () => state.listeners.delete(listener);
        },
        () => state.pullRequestsV2,
      ),
  };
});
vi.mock("@/lib/desktopFeatureFlags", async (importOriginal) => {
  const original = await importOriginal<typeof DesktopFeatureFlagsModule>();
  return {
    ...original,
    subscribeDesktopFeatureFlag: (
      ...args: Parameters<typeof original.subscribeDesktopFeatureFlag>
    ) => {
      const [name] = args;
      state.liveFlags.set(name, (state.liveFlags.get(name) ?? 0) + 1);
      const stop = original.subscribeDesktopFeatureFlag(...args);
      return () => {
        state.liveFlags.set(name, (state.liveFlags.get(name) ?? 1) - 1);
        stop();
      };
    },
  };
});

import { ComposerGitStatusSource } from "./ComposerGitStatusSource";

const settle = () =>
  new Promise((resolve) => {
    setTimeout(resolve, 0);
  });

function setPullRequestsV2(on: boolean) {
  state.pullRequestsV2 = on;
  for (const listener of state.listeners) listener();
}

function families(client: QueryClient) {
  return new Set(
    client
      .getQueryCache()
      .findAll()
      .filter((query: Query) => query.getObserversCount() > 0)
      .map((query: Query) => query.queryKey[0]),
  );
}

function renderSource(client: QueryClient) {
  const seen: unknown[] = [];
  render(
    <QueryClientProvider client={client}>
      <ComposerGitStatusSource sessionId="conv_1" hostId="host_1" workspace="/work/app">
        {(status) => {
          seen.push(status);
          return <span>{status.branchState}</span>;
        }}
      </ComposerGitStatusSource>
    </QueryClientProvider>,
  );
  return seen;
}

describe("ComposerGitStatusSource", () => {
  let client: QueryClient;
  beforeEach(async () => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    state.liveFlags.clear();
    const { workspaceMethodName } = await import("@/lib/workspaceApi");
    state.served = new Set(PULL_REQUEST_PAGE_METHODS.map(workspaceMethodName));
    resetPullRequestPageRoutesForTests();
    state.answerGate = null;
    state.routeChecks = 0;
    // The host never answers: only what each design starts matters here.
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
  });
  afterEach(() => {
    cleanup();
    client.clear();
    vi.unstubAllGlobals();
    setPullRequestsV2(false);
  });

  it("reads the classic way without the flag, and starts none of the new page's reads", async () => {
    const seen = renderSource(client);
    expect(seen.length).toBeGreaterThan(0);
    expect(families(client)).toContain("github-info");
    expect(families(client)).not.toContain("pr-page-github-info");
    expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG) ?? 0).toBe(0);
    // Nor does it ask the session's routes which page they serve.
    await act(async () => {
      await settle();
    });
    expect(state.routeChecks).toBe(0);
    expect(
      client.getQueryCache().find({ queryKey: ["pull-request-page-route"], exact: false }),
    ).toBeUndefined();
  });

  it("with Pull Requests v2, keeps the classic reads while the route is asked, then swaps", async () => {
    let answer: () => void = () => {};
    state.answerGate = new Promise((resolve) => {
      answer = resolve;
    });
    setPullRequestsV2(true);
    renderSource(client);
    await act(async () => {
      await settle();
    });
    expect(state.routeChecks).toBe(1);
    expect(families(client)).toContain("github-info");
    expect(families(client)).not.toContain("pr-page-github-info");
    await act(async () => {
      answer();
      await settle();
    });
    await waitFor(() => expect(families(client)).toContain("pr-page-github-info"));
    expect(families(client)).not.toContain("github-info");
  });

  it("with Pull Requests v2, reads the records the list shares and none of the classic ones", async () => {
    setPullRequestsV2(true);
    renderSource(client);
    await waitFor(() => expect(families(client)).toContain("pr-page-github-info"));
    expect(families(client)).not.toContain("github-info");
    expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG)).toBe(1);
  });

  it.each([
    ["serves fewer than the page's reads", () => new Set(["GetPullRequest"])],
    ["doesn't answer", () => null],
  ])(
    "with Pull Requests v2, keeps the classic reads where the session's host %s",
    async (_case, served) => {
      state.served = served();
      setPullRequestsV2(true);
      renderSource(client);
      await waitFor(() =>
        expect(
          client
            .getQueryCache()
            .find({ queryKey: ["pull-request-page-route", "conv_1"], exact: false })?.state.status,
        ).toBe("success"),
      );
      expect(families(client)).toContain("github-info");
      expect(families(client)).not.toContain("pr-page-github-info");
      expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG) ?? 0).toBe(0);
    },
  );

  it("swaps one design's reads for the other's whole as the flag changes", async () => {
    renderSource(client);
    act(() => setPullRequestsV2(true));
    await waitFor(() => expect(families(client)).toContain("pr-page-github-info"));
    expect(families(client)).not.toContain("github-info");
    act(() => setPullRequestsV2(false));
    expect(families(client)).toContain("github-info");
    expect(families(client)).not.toContain("pr-page-github-info");
    expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG)).toBe(0);
  });
});
