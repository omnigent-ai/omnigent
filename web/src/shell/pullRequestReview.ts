// Pure helpers for the pull request Changes tab's review navigation.

import type { FileDiffMetadata } from "@pierre/diffs";
import type { PullRequest, PullRequestChangedFile, PullRequestRepo } from "@/hooks/usePullRequests";
import { sourceRepository } from "@/shell/fileCommands/codeHostFileLink";

/** Files whose path or previous path contains `query`, ignoring case and slash direction. */
export function filterChangedPaths(
  files: PullRequestChangedFile[],
  query: string,
): PullRequestChangedFile[] {
  const needle = query.trim().replaceAll("\\", "/").toLowerCase();
  if (!needle) return files;
  return files.filter((file) =>
    [file.path, file.previous_path].some((path) =>
      path?.replaceAll("\\", "/").toLowerCase().includes(needle),
    ),
  );
}

/** Files matching the path filter, excluding those whose current `path` is in `hiddenPaths`. */
export function selectVisibleFiles(
  files: PullRequestChangedFile[],
  opts: { pathFilter: string; hiddenPaths: ReadonlySet<string> },
): PullRequestChangedFile[] {
  const matching = filterChangedPaths(files, opts.pathFilter);
  return opts.hiddenPaths.size
    ? matching.filter((file) => !opts.hiddenPaths.has(file.path))
    : matching;
}

/** One searchable string of the fetched patch: a file path or a line of its hunks. */
export interface PatchMatchTarget {
  /** Current path of the file whose section reveals the match. */
  path: string;
  kind: "line" | "path";
  side?: "additions" | "deletions";
  /** New-file number for additions and context, old-file number for deletions. */
  line?: number;
  /** The line without its newline, as the diff renders it; the path for `kind: "path"`. */
  text: string;
}

export interface Match {
  target: PatchMatchTarget;
  /** Character offsets into `target.text`. */
  start: number;
  end: number;
}

/** Path targets for every file, then the lines of each file's fetched hunks. */
export function buildSearchCorpus(
  diffs: ReadonlyMap<string, FileDiffMetadata>,
  files: PullRequestChangedFile[],
): PatchMatchTarget[] {
  const corpus: PatchMatchTarget[] = [];
  for (const file of files) {
    const diff = diffs.get(file.path);
    const previousPath = file.previous_path ?? diff?.prevName;
    corpus.push({ path: file.path, kind: "path", text: file.path });
    if (previousPath && previousPath !== file.path) {
      corpus.push({ path: file.path, kind: "path", text: previousPath });
    }
    if (diff) pushPatchLines(corpus, file.path, diff);
  }
  return corpus;
}

function pushPatchLines(corpus: PatchMatchTarget[], path: string, file: FileDiffMetadata) {
  for (const hunk of file.hunks) {
    for (const content of hunk.hunkContent) {
      for (const side of ["deletions", "additions"] as const) {
        // Context lines exist once, on the additions side.
        const count =
          content.type === "context" ? (side === "additions" ? content.lines : 0) : content[side];
        const start = side === "additions" ? content.additionLineIndex : content.deletionLineIndex;
        const hunkIndex = side === "additions" ? hunk.additionLineIndex : hunk.deletionLineIndex;
        const first = side === "additions" ? hunk.additionStart : hunk.deletionStart;
        const source = side === "additions" ? file.additionLines : file.deletionLines;
        for (let offset = 0; offset < count; offset++) {
          const text = source[start + offset];
          if (text === undefined) break;
          corpus.push({
            path,
            kind: "line",
            side,
            line: first + start - hunkIndex + offset,
            text: text.replace(/\r?\n$/, ""),
          });
        }
      }
    }
  }
}

/** Matches beyond this count are dropped and the result is marked truncated. */
export const MATCH_LIMIT = 10_000;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Every non-empty occurrence of `query` in the corpus, in corpus order. */
export function findMatches(
  corpus: readonly PatchMatchTarget[],
  query: string,
  opts: { matchCase: boolean; regex: boolean; limit: number },
): { matches: Match[]; truncated: boolean; invalid: boolean } {
  const matches: Match[] = [];
  // Whitespace-only queries are blank, so a stray space doesn't match every line.
  if (!query.trim()) return { matches, truncated: false, invalid: false };
  let pattern: RegExp;
  try {
    pattern = new RegExp(opts.regex ? query : escapeRegExp(query), opts.matchCase ? "g" : "gi");
  } catch {
    return { matches, truncated: false, invalid: true };
  }
  for (const target of corpus) {
    for (const found of target.text.matchAll(pattern)) {
      if (!found[0]) continue;
      if (matches.length === opts.limit) return { matches, truncated: true, invalid: false };
      matches.push({ target, start: found.index, end: found.index + found[0].length });
    }
  }
  return { matches, truncated: false, invalid: false };
}

/** Index of the first match in a file at or below `topPath` (in `filePaths` order), else 0. */
export function firstMatchAtOrBelow(
  matches: readonly Match[],
  filePaths: readonly string[],
  topPath: string | null,
): number {
  const order = new Map(filePaths.map((path, index) => [path, index]));
  const top = topPath === null ? 0 : (order.get(topPath) ?? 0);
  return Math.max(
    matches.findIndex((match) => (order.get(match.target.path) ?? 0) >= top),
    0,
  );
}

/**
 * Index in a refreshed match list for the previous match: the same target if it
 * still exists, else the nearest line in its file, else 0.
 */
export function refreshedMatchIndex(matches: readonly Match[], previous: Match): number {
  const { target, start } = previous;
  const same = matches.findIndex(
    (match) =>
      match.start === start &&
      match.target.path === target.path &&
      match.target.kind === target.kind &&
      match.target.side === target.side &&
      match.target.line === target.line &&
      match.target.text === target.text,
  );
  if (same >= 0) return same;
  // A path target has no line to measure from, so take its file's path match.
  if (target.kind === "path") {
    const pathMatch = matches.findIndex(
      (match) => match.target.path === target.path && match.target.kind === "path",
    );
    return pathMatch >= 0 ? pathMatch : 0;
  }
  // Line numbers only compare within a side: old and new numbering drift apart.
  const sameFile = (match: Match) => match.target.path === target.path;
  const sameSide = (match: Match) =>
    match.target.kind === target.kind && match.target.side === target.side;
  const candidates = matches.flatMap((match, index) => (sameFile(match) ? [{ index, match }] : []));
  const preferred = candidates.filter(({ match }) => sameSide(match));
  let nearest = 0;
  let nearestDistance = Infinity;
  for (const { index, match } of preferred.length ? preferred : candidates) {
    const distance = Math.abs((match.target.line ?? 0) - (target.line ?? 0));
    if (distance < nearestDistance) {
      nearest = index;
      nearestDistance = distance;
    }
  }
  return nearest;
}

const PR_PATH_MARKERS: Record<string, string> = {
  github: "/pull/",
  gitlab: "/-/merge_requests/",
  azure_devops: "/pullrequest/",
};

/** The web URL of the repository a PR URL belongs to, or null when the PR URL doesn't match the provider. */
export function pullRequestRepoUrl(provider: string | null, prUrl: string): string | null {
  const marker =
    provider && Object.hasOwn(PR_PATH_MARKERS, provider) ? PR_PATH_MARKERS[provider] : "";
  if (!marker) return null;
  // The marker must be followed by the PR number at the end, so a repository path
  // that contains the marker (e.g. `pull/issues/7`) doesn't match.
  const escaped = marker.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = new RegExp(`^(https?://.+)${escaped}\\d+(?:[/?#].*)?$`).exec(prUrl);
  return match ? match[1] : null;
}

const pathSegments = (branch: string) => branch.split("/").map(encodeURIComponent).join("/");
const BRANCH_PAGES: Record<string, (branch: string) => string> = {
  github: (branch) => `/tree/${pathSegments(branch)}`,
  gitlab: (branch) => `/-/tree/${pathSegments(branch)}`,
  azure_devops: (branch) => `?version=GB${encodeURIComponent(branch)}`,
};

/** The web page of `branch` in the repository at `repoUrl`, or null for an unknown provider. */
export function repositoryBranchUrl(
  provider: string | null,
  repoUrl: string,
  branch: string,
): string | null {
  const page = provider && Object.hasOwn(BRANCH_PAGES, provider) ? BRANCH_PAGES[provider] : null;
  return page ? `${repoUrl}${page(branch)}` : null;
}

/** `url` on the PR's own `host` as a repository's web URL: GitHub's a bare `owner/repo`. */
function sourceRepositoryUrl(provider: string | null, url: string, host: string): string | null {
  if (provider === "github") {
    const source = sourceRepository(url, host);
    return typeof source === "object" ? `https://${host}/${source.owner}/${source.repo}` : null;
  }
  // GitLab subgroups and Azure DevOps (`org/project/_git/repo`) take more segments.
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (
    parsed.protocol !== "https:" ||
    parsed.port ||
    parsed.username ||
    parsed.password ||
    parsed.search ||
    parsed.hash ||
    parsed.hostname.toLowerCase() !== host
  ) {
    return null;
  }
  const path = parsed.pathname.replace(/\/+$/, "");
  return path.split("/").length > 2 ? `${parsed.origin}${path}` : null;
}

function hostnameOf(url: string): string | null {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch {
    return null;
  }
}

/**
 * Where a session's repository and branch open on the code host, or null where that's unknown.
 * The repository is its PR's, else the checkout's GitHub repository. The branch links only where
 * its host confirms it under the name shown: an open PR's head, in the source repository the host
 * names on the PR's own host (a fork's for a fork PR). A local branch with no PR may never have
 * been pushed, and a merged or closed PR's branch is usually deleted, so those stay unlinked.
 */
export function sessionCodeHostLinks({
  provider,
  pullRequestUrl,
  pullRequest,
  checkoutRepository,
  branch,
}: {
  provider: string | null;
  /** The session's PR, read or not. */
  pullRequestUrl: string | null;
  /** That PR as its code host reported it, with the state the card shows; null until read. */
  pullRequest: Pick<PullRequest, "state" | "head_ref" | "head_repository_url"> | null;
  checkoutRepository: PullRequestRepo | null | undefined;
  branch: string | null;
}): { repoUrl: string | null; branchUrl: string | null } {
  const repoUrl =
    (pullRequestUrl ? pullRequestRepoUrl(provider, pullRequestUrl) : null) ??
    (provider === "github" && checkoutRepository?.name_with_owner
      ? `https://${checkoutRepository.host ?? "github.com"}/${checkoutRepository.name_with_owner}`
      : null);
  const host = pullRequestUrl ? hostnameOf(pullRequestUrl) : null;
  const openHead = pullRequest?.state.toUpperCase() === "OPEN" && pullRequest.head_ref === branch;
  // `head_repository_url` is undefined when the host didn't report it (its main PR read doesn't)
  // and null when the fork is gone; either way the branch's repository isn't known.
  const sourceUrl =
    openHead && host && typeof pullRequest.head_repository_url === "string"
      ? sourceRepositoryUrl(provider, pullRequest.head_repository_url, host)
      : null;
  const branchUrl = sourceUrl && branch ? repositoryBranchUrl(provider, sourceUrl, branch) : null;
  return { repoUrl, branchUrl };
}

function patchFileStatus(
  diff: FileDiffMetadata,
  previousPath: string | null,
): PullRequestChangedFile["status"] {
  if (diff.type === "new") return "created";
  if (diff.type === "deleted") return "deleted";
  return previousPath ? "renamed" : "modified";
}

const GIT_QUOTE_ESCAPES: Record<string, number> = {
  a: 7,
  b: 8,
  t: 9,
  n: 10,
  v: 11,
  f: 12,
  r: 13,
  '"': 34,
  "\\": 92,
};

/**
 * A patch path as the repository names it. Git quotes paths with special or non-ASCII
 * characters (`"caf\303\251.ts"`), escaping bytes in octal; anything else is returned as is.
 */
export function unquoteGitPath(path: string): string {
  if (path.length < 2 || !path.startsWith('"') || !path.endsWith('"')) return path;
  const bytes: number[] = [];
  const body = path.slice(1, -1);
  for (let index = 0; index < body.length; index++) {
    const char = body[index];
    if (char !== "\\") {
      bytes.push(...new TextEncoder().encode(char));
      continue;
    }
    const octal = /^[0-7]{3}/.exec(body.slice(index + 1));
    if (octal) {
      bytes.push(parseInt(octal[0], 8));
      index += 3;
      continue;
    }
    const escaped = GIT_QUOTE_ESCAPES[body[index + 1]];
    if (escaped === undefined) return path;
    bytes.push(escaped);
    index += 1;
  }
  return new TextDecoder().decode(new Uint8Array(bytes));
}

/** The files one commit's patch changes, in patch order, keyed and named by repository path. */
export function changedFilesFromPatch(
  diffs: ReadonlyMap<string, FileDiffMetadata>,
): PullRequestChangedFile[] {
  return [...diffs].map(([path, diff]) => {
    const prevName = diff.prevName ? unquoteGitPath(diff.prevName) : null;
    const previousPath = prevName && prevName !== path ? prevName : null;
    return {
      path,
      name: path.split("/").pop() ?? path,
      status: patchFileStatus(diff, previousPath),
      lines_added: diff.hunks.reduce((sum, hunk) => sum + hunk.additionLines, 0),
      lines_removed: diff.hunks.reduce((sum, hunk) => sum + hunk.deletionLines, 0),
      previous_path: previousPath,
      bytes: null,
      modified_at: null,
    };
  });
}

/**
 * The provider page for a changed file at the revision the list shows. Deleted files
 * link to the base repository at the base revision; others use the head (fork)
 * repository. Null when the repository or revision is unknown or the provider is unsupported.
 */
export function pullRequestFileUrl({
  provider,
  headRepoUrl,
  baseRepoUrl,
  headSha,
  baseSha,
  path,
  previousPath,
  status,
}: {
  provider: string | null;
  /** Absent from hosts that predate the field, so treat it as unknown. */
  headRepoUrl?: string | null;
  baseRepoUrl: string | null;
  headSha: string | null | undefined;
  baseSha: string | null | undefined;
  path: string;
  previousPath?: string | null;
  status: PullRequestChangedFile["status"];
}): string | null {
  const deleted = status === "deleted";
  const repo = deleted ? baseRepoUrl : headRepoUrl;
  const sha = deleted ? baseSha : headSha;
  if (!repo || !sha || !repo.startsWith("https://")) return null;
  const filePath = deleted ? (previousPath ?? path) : path;
  const encodedPath = filePath.split("/").map(encodeURIComponent).join("/");
  switch (provider) {
    case "github":
      return `${repo}/blob/${sha}/${encodedPath}`;
    case "gitlab":
      return `${repo}/-/blob/${sha}/${encodedPath}`;
    case "azure_devops":
      return `${repo}?path=/${encodedPath}&version=GC${sha}`;
    default:
      return null;
  }
}
