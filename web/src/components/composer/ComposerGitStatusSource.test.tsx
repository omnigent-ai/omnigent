// The composer's status reads, with the real classic and Pull Requests v2 hooks: each design's
// hooks mount only while it's on, so the classic composer starts nothing of the new page's.
import { type Query, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as DesktopFeatureFlagsModule from "@/lib/desktopFeatureFlags";
import { PULL_REQUEST_CHECKS_PACING_FLAG } from "@/lib/pullRequestChecksPacing";

const state = vi.hoisted(() => ({
  pullRequestsV2: false,
  listeners: new Set<() => void>(),
  /** The desktop flags subscribed now, by name, with how many readers each has. */
  liveFlags: new Map<string, number>(),
}));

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
  beforeEach(() => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    state.liveFlags.clear();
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

  it("reads the classic way without the flag, and starts none of the new page's reads", () => {
    const seen = renderSource(client);
    expect(seen.length).toBeGreaterThan(0);
    expect(families(client)).toContain("github-info");
    expect(families(client)).not.toContain("pr-page-github-info");
    expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG) ?? 0).toBe(0);
  });

  it("with Pull Requests v2, reads the records the list shares and none of the classic ones", () => {
    setPullRequestsV2(true);
    renderSource(client);
    expect(families(client)).toContain("pr-page-github-info");
    expect(families(client)).not.toContain("github-info");
    expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG)).toBe(1);
  });

  it("swaps one design's reads for the other's whole as the flag changes", () => {
    renderSource(client);
    act(() => setPullRequestsV2(true));
    expect(families(client)).toContain("pr-page-github-info");
    expect(families(client)).not.toContain("github-info");
    act(() => setPullRequestsV2(false));
    expect(families(client)).toContain("github-info");
    expect(families(client)).not.toContain("pr-page-github-info");
    expect(state.liveFlags.get(PULL_REQUEST_CHECKS_PACING_FLAG)).toBe(0);
  });
});
