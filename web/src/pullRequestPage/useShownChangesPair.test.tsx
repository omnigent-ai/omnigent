// Changes across a push: the previous push's files and patch stay, from the cache, until both of
// the latest push's land, and never for another PR or session, a failed read, or a purged half.

import { QueryClient, QueryClientProvider, type UseQueryResult } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import {
  pullRequestChangedFilesQueryOptions,
  pullRequestDiffQueryOptions,
  type PullRequestChangedFilesResult,
  type PullRequestDiffResponse,
} from "@/newPullRequestPage/hooks/usePullRequests";

import { useShownChangesPair } from "./useShownChangesPair";

const PR = "https://github.com/acme/app/pull/7";
const OTHER_PR = "https://github.com/acme/app/pull/8";
const SESSION = "conv_1";
const FIRST = "base:head-1";
const SECOND = "base:head-2";
const THIRD = "base:head-3";

type Files = PullRequestChangedFilesResult;
type Patch = PullRequestDiffResponse;

const filesAt = (revision: string): Files => ({
  available: true,
  data: [{ path: `${revision}.ts`, status: "modified" } as Files["data"][number]],
});
const patchAt = (revision: string): Patch => ({
  object: "session.github.pr_diff",
  patch: `PATCH ${revision}`,
});

/** A read's result as the panel's hooks give it: answered with `data`, reading, or failed. */
function result<Data>(data: Data | undefined, error: Error | null = null): UseQueryResult<Data> {
  const reading = data === undefined && !error;
  return {
    data,
    error,
    isLoading: reading,
    isPending: reading,
    isSuccess: data !== undefined,
    isError: !!error,
    status: error ? "error" : data === undefined ? "pending" : "success",
    fetchStatus: reading ? "fetching" : "idle",
    refetch: vi.fn(),
  } as unknown as UseQueryResult<Data>;
}

/** A read that is off, such as with the host offline: pending, and nothing running. */
function disabled<Data>(): UseQueryResult<Data> {
  return {
    ...result<Data>(undefined),
    isLoading: false,
    fetchStatus: "idle",
  } as UseQueryResult<Data>;
}

interface Live {
  revision: string;
  files: UseQueryResult<Files>;
  patch: UseQueryResult<Patch>;
  prUrl?: string;
  readSession?: string;
  /** The view marks a kept pair as outdated; on unless a test says otherwise. */
  keepPrevious?: boolean;
}

const filesKey = (revision: string, prUrl = PR, session = SESSION) =>
  pullRequestChangedFilesQueryOptions(session, prUrl, revision).queryKey;
const patchKey = (revision: string, prUrl = PR, session = SESSION) =>
  pullRequestDiffQueryOptions(session, prUrl, revision).queryKey;

/** Caches both halves at `revision`, as the panel's reads leave them once answered. */
function cachePair(client: QueryClient, revision: string, prUrl = PR, session = SESSION) {
  const files = filesAt(revision);
  const patch = patchAt(revision);
  client.setQueryData(filesKey(revision, prUrl, session), files);
  client.setQueryData(patchKey(revision, prUrl, session), patch);
  return { files, patch };
}

/** Changes for `PR`, with its live reads given by the test, on one QueryClient. */
function renderChanges(client: QueryClient, initial: Live) {
  return renderHook(
    ({ revision, files, patch, prUrl = PR, readSession = SESSION, keepPrevious = true }: Live) =>
      useShownChangesPair(readSession, prUrl, revision, files, patch, { keepPrevious }),
    {
      initialProps: initial,
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  );
}

/** A view that showed the first push's pair, then saw the second push start reading. */
function afterPush(overrides: Partial<Live> = {}) {
  const client = new QueryClient();
  const first = cachePair(client, FIRST);
  const view = renderChanges(client, {
    revision: FIRST,
    files: result(first.files),
    patch: result(first.patch),
  });
  const reading = {
    revision: SECOND,
    files: result<Files>(undefined),
    patch: result<Patch>(undefined),
  };
  view.rerender({ ...reading, ...overrides });
  return { client, first, view, reading };
}

describe("useShownChangesPair", () => {
  it("shows the live reads, not outdated, on the first load", () => {
    const client = new QueryClient();
    const files = result<Files>(undefined);
    const patch = result<Patch>(undefined);
    const view = renderChanges(client, { revision: FIRST, files, patch });
    expect(view.result.current).toEqual({
      changes: files,
      prDiff: patch,
      revision: FIRST,
      outdated: false,
    });
  });

  it("keeps the previous push's files and patch, marked outdated, while the new ones read", () => {
    const { first, view, reading } = afterPush();
    const shown = view.result.current;
    expect(shown.outdated).toBe(true);
    expect(shown.revision).toBe(FIRST);
    expect(shown.changes.data).toBe(first.files);
    expect(shown.prDiff.data).toBe(first.patch);
    expect(shown.changes.isLoading).toBe(false);
    expect(shown.prDiff.status).toBe("success");
    // Try again still asks the latest push's reads.
    shown.changes.refetch();
    shown.prDiff.refetch();
    expect(reading.files.refetch).toHaveBeenCalledOnce();
    expect(reading.patch.refetch).toHaveBeenCalledOnce();
  });

  it("keeps the previous pair until both halves of the latest push have answered", () => {
    const { first, view } = afterPush();
    const files = result(filesAt(SECOND));
    const patch = result(patchAt(SECOND));
    view.rerender({ revision: SECOND, files, patch: result<Patch>(undefined) });
    expect(view.result.current.outdated).toBe(true);
    expect(view.result.current.changes.data).toBe(first.files);

    view.rerender({ revision: SECOND, files, patch });
    expect(view.result.current).toEqual({
      changes: files,
      prDiff: patch,
      revision: SECOND,
      outdated: false,
    });
  });

  it("keeps the latest pair it showed across a second push", () => {
    const { client, view } = afterPush();
    const second = cachePair(client, SECOND);
    view.rerender({ revision: SECOND, files: result(second.files), patch: result(second.patch) });
    view.rerender({
      revision: THIRD,
      files: result<Files>(undefined),
      patch: result<Patch>(undefined),
    });
    expect(view.result.current.revision).toBe(SECOND);
    expect(view.result.current.changes.data).toBe(second.files);
  });

  it("shows the loading state where the view doesn't mark a kept pair", () => {
    const { view, reading } = afterPush({ keepPrevious: false });
    expect(view.result.current).toEqual({
      changes: reading.files,
      prDiff: reading.patch,
      revision: SECOND,
      outdated: false,
    });
  });

  it("shows a failed read of the latest push instead of the previous pair", () => {
    const failed = result<Patch>(undefined, new Error("offline"));
    const { view } = afterPush({ patch: failed });
    expect(view.result.current.outdated).toBe(false);
    expect(view.result.current.prDiff).toBe(failed);
  });

  it("keeps nothing while the latest push's reads are off, such as with the host offline", () => {
    const off = afterPush({ files: disabled<Files>(), patch: disabled<Patch>() });
    expect(off.view.result.current.outdated).toBe(false);
    expect(off.view.result.current.revision).toBe(SECOND);
    // One half answered and the other off: that half would never come.
    const half = afterPush({ files: result(filesAt(SECOND)), patch: disabled<Patch>() });
    expect(half.view.result.current.outdated).toBe(false);
    const mirror = afterPush({ files: disabled<Files>(), patch: result(patchAt(SECOND)) });
    expect(mirror.view.result.current.outdated).toBe(false);
  });

  it("keeps the previous pair while a read is queued, as when the browser is offline", () => {
    const paused = { ...result<Patch>(undefined), fetchStatus: "paused" } as UseQueryResult<Patch>;
    const { view } = afterPush({ patch: paused });
    expect(view.result.current.outdated).toBe(true);
  });

  it("keeps nothing once the PR has no head or base, and never a pair read without them", () => {
    const { view } = afterPush({ revision: ":" });
    expect(view.result.current).toMatchObject({ revision: ":", outdated: false });

    // A pair shown at `:`, before the PR's revision was known, is no previous push.
    const client = new QueryClient();
    const unpinned = cachePair(client, ":");
    const early = renderChanges(client, {
      revision: ":",
      files: result(unpinned.files),
      patch: result(unpinned.patch),
    });
    early.rerender({
      revision: FIRST,
      files: result<Files>(undefined),
      patch: result<Patch>(undefined),
    });
    expect(early.result.current).toMatchObject({ revision: FIRST, outdated: false });
  });

  it("keeps nothing for another PR or another read session", () => {
    const otherPr = afterPush({ prUrl: OTHER_PR });
    expect(otherPr.view.result.current.outdated).toBe(false);
    const otherSession = afterPush({ readSession: "conv_2" });
    expect(otherSession.view.result.current.outdated).toBe(false);
  });

  it("drops the kept pair once either half leaves the cache", () => {
    const { client, view, reading } = afterPush();
    expect(view.result.current.outdated).toBe(true);
    act(() => client.removeQueries({ queryKey: patchKey(FIRST), exact: true }));
    expect(view.result.current).toEqual({
      changes: reading.files,
      prDiff: reading.patch,
      revision: SECOND,
      outdated: false,
    });
  });
});
