// What Changes shows while a push's new files and patch are read: the pair it last showed for
// the same PR and read session at the previous revision, read straight from the cache. It holds
// only that revision, never its data, so a purged half or another PR or session shows nothing.

import { hashKey, type QueryKey, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";

import {
  pullRequestChangedFilesQueryOptions,
  pullRequestDiffQueryOptions,
} from "@/newPullRequestPage/hooks/usePullRequests";

/** The files and patch Changes shows, at `revision`; `outdated` while that's a previous push's. */
export interface ShownChangesPair<Files, Patch> {
  changes: UseQueryResult<Files>;
  prDiff: UseQueryResult<Patch>;
  revision: string;
  outdated: boolean;
}

/** The PR, read session and revision whose files and patch Changes last showed together. */
interface ShownRead {
  readSession: string;
  prUrl: string;
  revision: string;
}

/**
 * The pair to show for `prUrl` at `revision`, from `changes` and `prDiff` read at it. While every
 * half still to come is being read, and neither failed, it's the pair last shown for the same PR
 * and read session at an earlier revision, where both halves are still cached. A read that is
 * off, such as with the host offline, keeps nothing. Only where `keepPrevious`: a view that
 * marks the kept pair as outdated.
 */
export function useShownChangesPair<Files, Patch>(
  readSession: string | undefined,
  prUrl: string | undefined,
  revision: string,
  changes: UseQueryResult<Files>,
  prDiff: UseQueryResult<Patch>,
  { keepPrevious }: { keepPrevious: boolean },
): ShownChangesPair<Files, Patch> {
  const complete = changes.data !== undefined && prDiff.data !== undefined;
  const shown = useRef<ShownRead | null>(null);
  useEffect(() => {
    if (complete && readSession && prUrl && isPinned(revision)) {
      shown.current = { readSession, prUrl, revision };
    }
  }, [complete, readSession, prUrl, revision]);

  const previous = shown.current;
  const keeps =
    keepPrevious &&
    !complete &&
    !changes.error &&
    !prDiff.error &&
    stillReading(changes) &&
    stillReading(prDiff) &&
    isPinned(revision) &&
    previous !== null &&
    previous.readSession === readSession &&
    previous.prUrl === prUrl &&
    previous.revision !== revision;
  const filesKey = keeps
    ? pullRequestChangedFilesQueryOptions(readSession, prUrl, previous.revision).queryKey
    : null;
  const patchKey = keeps
    ? pullRequestDiffQueryOptions(readSession, prUrl, previous.revision).queryKey
    : null;
  const keptFiles = useCachedData<Files>(filesKey);
  const keptPatch = useCachedData<Patch>(patchKey);

  if (!keeps || keptFiles === undefined || keptPatch === undefined) {
    return { changes, prDiff, revision, outdated: false };
  }
  return {
    changes: kept(changes, keptFiles),
    prDiff: kept(prDiff, keptPatch),
    revision: previous.revision,
    outdated: true,
  };
}

/** Whether `revision` names both a base and a head, as `base:head`; `":"` names neither. */
function isPinned(revision: string): boolean {
  const [base, head] = revision.split(":");
  return !!base && !!head;
}

/** Whether `result` has answered, or is reading or queued to; a read that is off isn't. */
function stillReading(result: UseQueryResult<unknown>): boolean {
  return result.data !== undefined || result.fetchStatus !== "idle";
}

/** The data cached under `queryKey`, kept current as the cache changes; none without a key. */
function useCachedData<Data>(queryKey: QueryKey | null): Data | undefined {
  const client = useQueryClient();
  const hash = queryKey ? hashKey(queryKey) : null;
  const subscribe = useCallback(
    (onChange: () => void) => (hash ? client.getQueryCache().subscribe(onChange) : () => {}),
    [client, hash],
  );
  const read = () =>
    hash ? (client.getQueryCache().get(hash)?.state.data as Data | undefined) : undefined;
  return useSyncExternalStore(subscribe, read, read);
}

/** `result` as if it held `data`: settled, with the live read's own controls. */
function kept<Data>(result: UseQueryResult<Data>, data: Data): UseQueryResult<Data> {
  return {
    ...result,
    data,
    isLoading: false,
    isPending: false,
    isSuccess: true,
    status: "success",
  } as UseQueryResult<Data>;
}
