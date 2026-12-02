import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  pullRequestRecordKey,
  pullRequestRecordUrl,
  sessionRecordOwner,
} from "@/lib/pullRequestRecord";

import { SHARED_SESSION_PULL_REQUEST_READS } from "./sharedSessionPullRequestReads";
import { usePullRequestInfos } from "./usePullRequests";

const PR = "https://github.com/acme/app/pull/1";

function refreshWith(client: QueryClient, sessionId: string | undefined) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => SHARED_SESSION_PULL_REQUEST_READS.useRefresh(sessionId), { wrapper })
    .result.current;
}

describe("the composer's Pull Requests v2 refresh", () => {
  it("reads the session's PR info records again, and no other session's or family's", async () => {
    const client = new QueryClient();
    const keys = {
      info: ["pr-page-github-info", "conv_1"],
      record: ["pr-page-github-info", "conv_1", PR],
      otherSession: ["pr-page-github-info", "conv_2", PR],
      files: ["pr-page-github-changed-files", "conv_1", PR, "rev"],
    };
    for (const key of Object.values(keys)) client.setQueryData(key, "cached");
    await refreshWith(client, "conv_1")();
    const stale = (key: readonly unknown[]) => client.getQueryState(key)!.isInvalidated;
    expect(stale(keys.info)).toBe(true);
    expect(stale(keys.record)).toBe(true);
    expect(stale(keys.otherSession)).toBe(false);
    expect(stale(keys.files)).toBe(false);
  });

  it("does nothing without a session", async () => {
    const client = new QueryClient();
    client.setQueryData(["pr-page-github-info", "conv_1"], "cached");
    await refreshWith(client, undefined)();
    expect(client.getQueryState(["pr-page-github-info", "conv_1"])!.isInvalidated).toBe(false);
  });
});

describe("the composer's Pull Requests v2 details", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("read a linked PR as the same record the list reads, one query between them", () => {
    // The host never answers: only which queries the two readers share matters here.
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    renderHook(
      () => {
        SHARED_SESSION_PULL_REQUEST_READS.useDetails("conv_1", [PR]);
        usePullRequestInfos("conv_1", [PR], { poll: "list" });
      },
      { wrapper },
    );
    const records = client
      .getQueryCache()
      // Any record of the PR, by the URL its key names, whatever its family or owner.
      .findAll({ predicate: (query) => pullRequestRecordUrl(query.queryKey) === PR });
    expect(records.map((query) => query.queryKey)).toEqual([
      pullRequestRecordKey("pr-page-github-info", PR, sessionRecordOwner("conv_1")),
    ]);
    expect(records[0]!.getObserversCount()).toBe(2);
    client.clear();
  });
});
