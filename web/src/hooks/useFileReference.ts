import { useEffect } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import type { FileReference } from "@/lib/fileReferences";
import { worthSearching } from "@/lib/fileReferences";
import { absoluteWorkspacePath } from "@/lib/composerContext";
import { requestSandboxWake } from "@/hooks/useSandboxAutoWake";
import {
  fetchWorkspaceFileSearch,
  resolveChatFilePath,
  useSessionTurnEndedAt,
  useWorkspaceServeable,
  workspaceDirListingQuery,
  workspaceListingVerdict,
  workspaceParentDirectory,
  type DirListingPage,
} from "@/hooks/useWorkspaceChangedFiles";
import {
  type FilePosition,
  useFileViewer,
  useFileViewerConversationId,
  useFolderOpener,
  useChangedPathsLoading,
  useChatLinkWorkspacePaths,
  useIsChangedPath,
  useWorkspacePaths,
  useWorkspaceSandboxResumable,
} from "@/shell/FileViewerContext";

export type FileReferenceStatus =
  "file" | "folder" | "pending" | "missing" | "invalid" | "unavailable";

export interface ResolvedFileReference {
  status: FileReferenceStatus;
  open: (() => void) | null;
  path: string;
  copyPath: string;
  candidateIndex: number;
  verified: boolean;
}

export interface FileReferenceOptions {
  search?: boolean;
  position?: FilePosition | null;
  openWhileAsleep?: boolean;
}

type CandidateResolution = { path: string } | "pending" | null;

export function resolveReferenceCandidate(
  candidate: string,
  root: string | null,
  home: string | null,
): CandidateResolution {
  let text = candidate;
  if (text.startsWith("../")) {
    if (!root) return "pending";
    text = normalizeAbsolute(`${root.replace(/\/+$/, "")}/${text}`);
    if (!text) return null;
  }
  const resolution = resolveChatFilePath(text, root, home);
  if (resolution) return { path: resolution.path };
  if ((text.startsWith("/") && !root) || (text.startsWith("~") && !home)) return "pending";
  return null;
}

function normalizeAbsolute(path: string): string {
  const out: string[] = [];
  for (const segment of path.split("/")) {
    if (segment === "" || segment === ".") continue;
    if (segment === "..") {
      if (!out.length) return "";
      out.pop();
    } else out.push(segment);
  }
  return `/${out.join("/")}`;
}

type CandidateState = "file" | "folder" | "missing" | "pending";

function candidateState(
  listing: { data?: DirListingPage | null; isSuccess: boolean },
  path: string,
): CandidateState {
  const verdict = workspaceListingVerdict(listing.data, path);
  if (verdict.exists) return "file";
  if (verdict.isDirectory) return "folder";
  return verdict.settled && listing.isSuccess ? "missing" : "pending";
}

export function useFileReference(
  reference: FileReference | null,
  options: FileReferenceOptions = {},
): ResolvedFileReference {
  const openFile = useFileViewer();
  const openFolder = useFolderOpener();
  const isChangedPath = useIsChangedPath();
  const changedPathsLoading = useChangedPathsLoading();
  const conversationId = useFileViewerConversationId();
  const { root, home } = useChatLinkWorkspacePaths();
  const environmentRoot = useWorkspacePaths().root;
  const serveable = useWorkspaceServeable(conversationId);
  const sandboxResumable = useWorkspaceSandboxResumable();
  const queryClient = useQueryClient();
  const runnerOnline = useSessionRunnerOnline(conversationId);

  const candidates = reference?.candidates ?? [];
  const renderedAt = firstRenderedAt(`${conversationId}\n${candidates.join("\n")}`);
  const turnEndedAt = useSessionTurnEndedAt(conversationId);
  const resolutions = candidates.map((candidate) => {
    const resolution = resolveReferenceCandidate(candidate, root, home);
    return resolution === null && environmentRoot === null && /^[/~]/.test(candidate)
      ? "pending"
      : resolution;
  });
  const resolvedPaths = resolutions.map((resolution) =>
    resolution && resolution !== "pending" ? resolution.path : null,
  );
  const folderHintAt = (index: number) =>
    reference?.candidateFolderHints?.[index] ?? reference?.folderHint ?? false;
  const changed = resolvedPaths.map(
    (path, index) => !folderHintAt(index) && !!path && !path.startsWith("/") && isChangedPath(path),
  );
  const firstChanged = changed.indexOf(true);
  const checking = !!openFile && serveable !== false && !!conversationId;

  const listings = useQueries({
    queries: resolvedPaths.map((path, index) =>
      workspaceDirListingQuery(
        conversationId,
        path === null ? null : workspaceParentDirectory(path),
        checking && (firstChanged < 0 || index < firstChanged),
        queryClient,
        runnerOnline,
      ),
    ),
  });

  let winner = -1;
  let winnerKind: "file" | "folder" = "file";
  let undecided = false;
  for (let index = 0; index < candidates.length; index += 1) {
    const resolution = resolutions[index];
    if (resolution === null) continue;
    if (resolution === "pending") {
      undecided = true;
      break;
    }
    if (changed[index]) {
      winner = index;
      break;
    }
    const query = listings[index];
    let state = candidateState(query, resolution.path);
    if (state === "pending" && !checking) continue;
    if (state === "missing" && missIsOutdated(query, renderedAt)) state = "pending";
    if (state === "file" && folderHintAt(index)) state = "missing";
    if (state === "pending") {
      undecided = true;
      break;
    }
    if (state === "missing") continue;
    winner = index;
    winnerKind = state;
    break;
  }
  const anyResolved = resolvedPaths.some((path) => path !== null);
  const allMissing = winner < 0 && !undecided && anyResolved;

  const searchable =
    !!reference && options.search !== false && allMissing && checking && worthSearching(reference);
  const searchTerms = searchable ? searchSuffixes(resolvedPaths) : [];
  const searchName = searchTerms.length ? baseName(searchTerms[0]) : "";
  const search = useQuery({
    queryKey: ["file-reference-search", conversationId, searchName],
    queryFn: ({ signal }) =>
      fetchWorkspaceFileSearch(conversationId!, searchName, "", "", "", signal),
    enabled: searchable && !!searchName && !!conversationId && !changedPathsLoading,
    staleTime: 5 * 60_000,
  });
  let searchMatch: string | null = null;
  let searchPending = false;
  if (searchable && searchName && changedPathsLoading) searchPending = true;
  else if (searchable && searchName) {
    const result = search.data;
    if (!search.isSuccess || !result || result.unavailable) searchPending = true;
    else {
      const matches = result.files.filter(
        (file) =>
          file.type !== "directory" &&
          searchTerms.some((term) => file.path === term || file.path.endsWith(`/${term}`)),
      );
      const complete = !result.truncated && !result.hasMore;
      if (matches.length === 1 && complete) searchMatch = matches[0].path;
      else if (matches.length || !complete || missIsOutdated(search, renderedAt)) {
        searchPending = true;
      }
    }
  }

  // An unresolved reference checks again once a turn ends, as the agent may have written it.
  const checkedSince = winner < 0 && !searchMatch ? Math.max(renderedAt, turnEndedAt) : renderedAt;
  const outdated = listings
    .map((query, index) => {
      const path = resolvedPaths[index];
      if (!checking || path === null || !query.isSuccess || query.isFetching) return false;
      return candidateState(query, path) === "missing" && missIsOutdated(query, checkedSince);
    })
    .join();
  const searchOutdated =
    searchable &&
    !changedPathsLoading &&
    search.isSuccess &&
    !search.isFetching &&
    !searchMatch &&
    missIsOutdated(search, checkedSince);
  useEffect(() => {
    outdated.split(",").forEach((flag, index) => {
      if (flag === "true") void listings[index]?.refetch({ cancelRefetch: false });
    });
    if (searchOutdated) void search.refetch({ cancelRefetch: false });
  }, [outdated, searchOutdated, listings, search]);

  const citation =
    (winner >= 0 ? reference?.candidateCitations?.[winner] : undefined) ?? reference?.citation;
  const position: FilePosition | null =
    options.position ??
    (citation?.line
      ? {
          line: citation.line,
          ...(citation.column ? { column: citation.column } : {}),
          ...(citation.endLine ? { endLine: citation.endLine } : {}),
        }
      : null);

  const foundPath = winner >= 0 ? resolvedPaths[winner] : searchMatch;
  const firstPath = resolvedPaths.find((path) => path !== null) ?? null;
  const shownPath = foundPath ?? firstPath;
  const copyPath =
    shownPath === null
      ? (citation?.path ?? "")
      : (absoluteWorkspacePath(shownPath, root) ?? shownPath);
  const base = { path: shownPath ?? "", copyPath, candidateIndex: winner, verified: !!foundPath };

  if (!reference) return { ...base, status: "invalid", open: null };
  if (!openFile) return { ...base, status: "unavailable", open: null };

  const wake = () => {
    if (sandboxResumable && serveable !== true && conversationId)
      requestSandboxWake(conversationId);
  };
  const openAt = (path: string) => () => {
    wake();
    if (position) openFile(path, position);
    else openFile(path);
  };

  if (foundPath) {
    if (winnerKind === "folder" && winner >= 0) {
      const absolute = absoluteWorkspacePath(foundPath, root);
      return {
        ...base,
        status: "folder",
        open: openFolder && absolute ? () => openFolder(absolute) : null,
      };
    }
    return { ...base, status: "file", open: openAt(foundPath) };
  }
  if (
    options.openWhileAsleep &&
    sandboxResumable &&
    firstPath !== null &&
    !reference.folderHint &&
    (serveable !== true || undecided || searchPending || !checking)
  ) {
    return { ...base, status: "file", open: openAt(firstPath) };
  }
  if (undecided || searchPending) return { ...base, status: "pending", open: null };
  if (!anyResolved) return { ...base, status: "invalid", open: null };
  if (!checking) return { ...base, status: "pending", open: null };
  return { ...base, status: "missing", open: null };
}

const firstRendered = new Map<string, number>();

function firstRenderedAt(key: string): number {
  let time = firstRendered.get(key);
  if (time === undefined) {
    if (firstRendered.size >= 10_000) firstRendered.clear();
    time = Date.now();
    firstRendered.set(key, time);
  }
  return time;
}

function missIsOutdated(query: { dataUpdatedAt: number }, renderedAt: number): boolean {
  return query.dataUpdatedAt < renderedAt;
}

function searchSuffixes(paths: (string | null)[]): string[] {
  return paths.filter((path): path is string => !!path && !path.startsWith("/"));
}

function baseName(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}
